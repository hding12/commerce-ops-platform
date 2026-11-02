"""S7-01af 渠道发布可选属性 VLM 建议 Application 服务测试（无 IO / 无网络）。

覆盖（代表性正反例，不做 fuzz；``AiService`` 为**真实统一服务** + fake provider）：

- 成功：白名单属性按官方 Schema 顺序返回，`to_public()` 回显实际 hero/source
  Revision；``ai.run`` 恰一次；clock / run_id_factory 各恰一次。
- 上下文最小化：只含商品事实/变体/图片映射 + 官方候选 + 用户描述；**不含**
  channel_account_key / credential_ref；价格类属性不进候选。
- 输出二次校验：未知属性 ID、额外字段、必填/变体维度属性、非字符串值、空白值、
  控制字符、超长值、域外枚举一律稳定拒绝；空结果 ``{}`` 合法。
- 授权先于任何 IO：缺 READ 或缺 AI_INVOKE → 稳定 403，inputs/catalog/provider
  零调用；Application 自身校验（不依赖 Web 层）。
- 依赖边界：inputs 未知异常 / catalog 未知异常 → 稳定 ConfigurationError；
  catalog 结果类型违约 / 类目漂移 / 重复属性 → 稳定 InvalidStateError。
- Revision/hero 漂移：投影 Revision 或 hero 版本与请求不一致 → 稳定拒绝。
- provider 失败（超时/传输/凭证/未知异常）：稳定 ``provider_unavailable``，且
  不泄漏模型原文 / provider 异常文本 / 账号信息。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any

import pytest

from commerce_ops.application.ai import (
    AiCapability,
    AiRunMedia,
    ProfileSnapshot,
    ProviderCredentialError,
    ProviderKind,
    ProviderTextResponse,
    ProviderTimeoutError,
    ProviderTransportError,
)
from commerce_ops.application.ai.service import AiService
from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.channel.adapter import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategoryAttribute,
    CategoryAttributeValueLabel,
    CategoryTreeNode,
    CategoryTreeResult,
)
from commerce_ops.application.channel.optional_attributes import (
    MAX_ATTRIBUTE_VALUE,
    MAX_DESCRIPTION,
    ChannelOptionalAttributeService,
    OptionalAttributeInputSnapshot,
    OptionalAttributeSuggestion,
    is_decision_or_sensitive_key,
    _apply_paris_policy_defaults,
    _paris_policy_default_value,
    _variant_keys,
)
from commerce_ops.application.channel.attribute_evidence import EvidenceClaim
from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
    Source,
)

UTC = dt.timezone.utc
T0 = dt.datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC)

_IMG = b"synthetic-hero-image-bytes"
_IMG_SHA = hashlib.sha256(_IMG).hexdigest()

_REQUIRED = "MLC-REQUIRED"
_VARIATION = "MLC-VARIATION"
_MATERIAL = "MLC-MATERIAL"
_FIT = "MLC-FIT"
_PRICE = "PRICE"
_FIXED = "CATALOG_TITLE"
_FIXED_VARIATION = "FIXED_VARIANT"


def _media(data: bytes = _IMG) -> AiRunMedia:
    return AiRunMedia(
        hashlib.sha256(data).hexdigest(), "image/png", hashlib.sha256(data).hexdigest(), data,
    )


class RecordingProvider:
    """fake ModelProvider：记录 (AiRunRequest, timeout)；可注入 raw/异常。"""

    def __init__(self, raw_text: str | None = None, error: Exception | None = None) -> None:
        self.raw_text = raw_text
        self.error = error
        self.calls: list[tuple[Any, float]] = []

    def complete(self, request: object, *, timeout_seconds: float) -> ProviderTextResponse:
        self.calls.append((request, timeout_seconds))
        if self.error is not None:
            raise self.error
        raw_text = self.raw_text if self.raw_text is not None else "{}"
        # 旧 fake fixture 未提供变体块时补一个空字段，模拟兼容的完整模型响应。
        try:
            payload = json.loads(raw_text)
            if isinstance(payload, dict) and "variant_attributes" not in payload:
                payload["variant_attributes"] = {"v-1": {_VARIATION: ""}}
                raw_text = json.dumps(payload)
        except Exception:
            pass
        return ProviderTextResponse(raw_text=raw_text)


def _profile(**overrides: object) -> ProfileSnapshot:
    defaults: dict[str, object] = {
        "profile_key": "channel_category_assistance_v1",
        "task_type": "channel_category_assistance",
        "provider_kind": ProviderKind.OPENAI_COMPATIBLE,
        "base_url": "https://api.example.com/v1",
        "model": "gpt-4o-mini",
        "prompt_version": "2026-09-13",
        "schema_version": "2026-09-13",
        "capabilities": (AiCapability.TEXT, AiCapability.VISION),
        "parameters": {"temperature": 0.1},
        "credential_ref": "openai.primary",
    }
    defaults.update(overrides)
    return ProfileSnapshot(**defaults)  # type: ignore[arg-type]


def _account(**overrides: object) -> ChannelAccount:
    defaults: dict[str, object] = {
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": "acct-ml-001",
        "display_name": "Cuenta Demo",
        "credential_ref": "cred-ml-primary",
        "status": ChannelAccountStatus.ENABLED,
        "config_profile": {"listing_type_id": "gold_special"},
        "created_at": T0,
    }
    defaults.update(overrides)
    return ChannelAccount(**defaults)  # type: ignore[arg-type]


def _ctx(*capabilities: Capability) -> ExecutionContext:
    return ExecutionContext(
        actor="editor-1", source=Source.WEB, capabilities=frozenset(capabilities),
    )


def _catalog_attributes() -> tuple[CategoryAttribute, ...]:
    return (
        CategoryAttribute(attribute_id=_REQUIRED, required=True),
        CategoryAttribute(attribute_id=_VARIATION, allow_variations=True),
        CategoryAttribute(attribute_id=_MATERIAL),
        CategoryAttribute(attribute_id=_FIT, domain=("Regular", "Slim")),
        CategoryAttribute(attribute_id=_PRICE),
        CategoryAttribute(attribute_id=_FIXED, read_only=True),
        CategoryAttribute(attribute_id=_FIXED_VARIATION, required=True, allow_variations=True, read_only=True),
        CategoryAttribute(attribute_id="SALE_PRICE"),
        CategoryAttribute(attribute_id="UNIT_COST"),
    )


class FakeCatalog:
    """记录调用并返回官方 Schema 的 fake 官方目录（结构 conform Protocol）。"""

    def __init__(
        self,
        *,
        attributes: tuple[CategoryAttribute, ...] | None = None,
        category_id: str = "MLC1051",
        result: object | None = None,
        error: Exception | None = None,
        tree_result: CategoryTreeResult | None = None,
    ) -> None:
        self.attributes = attributes if attributes is not None else _catalog_attributes()
        self.category_id = category_id
        self.result = result
        self.error = error
        self.calls: list[tuple[Any, str]] = []
        self.tree_result = tree_result
        self.tree_calls: list[tuple[Any, str]] = []

    def category_tree(self, account: object, family_id: str) -> CategoryTreeResult:
        self.tree_calls.append((account, family_id))
        if self.tree_result is not None:
            return self.tree_result
        return CategoryTreeResult(family_id, (
            CategoryTreeNode("LEAF-1", "Accesorios", "Moda > Accesorios", True),
        ))

    def attribute_schema(self, account: object, category_id: str) -> Any:
        self.calls.append((account, category_id))
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        return AttributeSchemaResult(
            category_id=self.category_id, attributes=self.attributes,
        )

    def variant_attribute_schema(self, account: object, category_id: str) -> Any:
        return AttributeSchemaResult(category_id=category_id, attributes=())


def _snapshot(
    *,
    source_revision_id: str = "rev-2",
    hero_version_id: str = "hv-ready-2",
    context: dict[str, Any] | None = None,
    media: tuple[AiRunMedia, ...] | None = None,
) -> OptionalAttributeInputSnapshot:
    return OptionalAttributeInputSnapshot(
        source_revision_id=source_revision_id,
        hero_version_id=hero_version_id,
        context=context if context is not None else {
            "product": {
                "product_key": "calzas-rojas",
                "facts": [{"field": "material", "value": "Algodón"}],
            },
            "variants": [{"variant_key": "v-1", "image_id": _IMG_SHA}],
            "images": [{"position": 1, "image_id": _IMG_SHA, "variant_keys": ["v-1"]}],
        },
        media=media if media is not None else (_media(),),
    )


class FakeInputs:
    """记录调用并返回固定快照（或注入异常）的 fake 输入投影。"""

    def __init__(
        self, snapshot: OptionalAttributeInputSnapshot | None = None,
        error: Exception | None = None,
    ) -> None:
        self.snapshot = snapshot if snapshot is not None else _snapshot()
        self.error = error
        self.calls: list[dict[str, object]] = []

    def load(self, context: object, **kwargs: object) -> OptionalAttributeInputSnapshot:
        self.calls.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        return self.snapshot

    def load_text(self, context: object, **kwargs: object) -> OptionalAttributeInputSnapshot:
        self.calls.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        return self.snapshot


class Harness:
    """真实 AiService + 记录 provider / fake catalog / fake inputs。"""

    def __init__(
        self,
        *,
        raw_text: str | None = None,
        provider_error: Exception | None = None,
        catalog: object | None = None,
        inputs: object | None = None,
        profile: ProfileSnapshot | None = None,
    ) -> None:
        self.provider = RecordingProvider(raw_text=raw_text, error=provider_error)
        self.catalog = catalog if catalog is not None else FakeCatalog()
        self.inputs = inputs if inputs is not None else FakeInputs()
        self.clock_reads: list[dt.datetime] = []
        self.factory_calls: list[dt.datetime] = []

        def clock() -> dt.datetime:
            self.clock_reads.append(T0)
            return T0

        def run_id_factory(at: dt.datetime) -> str:
            self.factory_calls.append(at)
            return f"ch-ai-{len(self.factory_calls):04d}"

        self.service = ChannelOptionalAttributeService(
            ai=AiService(provider=self.provider),
            profile=profile or _profile(),
            catalog=self.catalog,
            inputs=self.inputs,
            run_id_factory=run_id_factory,
            clock=clock,
        )

    def suggest(self, *, account: ChannelAccount | None = None,
                **overrides: object) -> OptionalAttributeSuggestion:
        params: dict[str, object] = {
            "product_key": "calzas-rojas",
            "source_revision_id": "rev-2",
            "category_id": "MLC1051",
        }
        params.update(overrides)
        return self.service.suggest(
            account or _account(),
            _ctx(Capability.READ, Capability.AI_INVOKE),
            **params,  # type: ignore[arg-type]
        )

    def request(self) -> Any:
        assert len(self.provider.calls) == 1
        return self.provider.calls[0][0]


def _reason(exc: pytest.ExceptionInfo[Exception], reason: str) -> None:
    assert isinstance(exc.value, InvalidArgumentError)
    assert exc.value.details.get("reason") == reason


# ---------------------------------------------------------------------------
# 成功路径 / 上下文最小化
# ---------------------------------------------------------------------------


def test_rejected_variant_suggestion_is_serialized_separately():
    result = OptionalAttributeSuggestion(
        attributes=(), hero_version_id="hero", source_revision_id="rev",
        rejected_variant_suggestions=(("variant-red", (("SIZE", "XXXL", "model_output_invalid"),)),),
    ).to_public()
    assert result["rejected_variant_suggestions"] == {"variant-red": {
        "SIZE": {"value": "XXXL", "reason": "model_output_invalid"}}}
    assert result["variant_attributes"] == {}


def test_success_returns_whitelisted_attributes_in_schema_order() -> None:
    harness = Harness(raw_text=json.dumps({_FIT: "Regular", _MATERIAL: "Algodón"}))
    result = harness.suggest(
        description="  Tela liviana para verano  ", hero_version_id="hv-ready-2")

    assert isinstance(result, OptionalAttributeSuggestion)
    assert result.attributes == ((_MATERIAL, "Algodón"), (_FIT, "Regular"))
    assert result.to_public() == {
        "attributes": {_MATERIAL: "Algodón", _FIT: "Regular"},
        "unfilled_attributes": {},
        "variant_attributes": {},
        "unfilled_variant_attributes": {"v-1": {_VARIATION: "insufficient_evidence"}},
        "hero_version_id": "hv-ready-2",
        "source_revision_id": "rev-2",
    }
    request = harness.request()
    assert len(request.media) == 1
    assert request.media[0].media_id == _IMG_SHA
    assert len(harness.clock_reads) == 1
    assert len(harness.factory_calls) == 1
    assert harness.inputs.calls == [{
        "product_key": "calzas-rojas",
        "source_revision_id": "rev-2",
        "hero_version_id": "hv-ready-2",
    }]
    assert harness.catalog.calls[0][1] == "MLC1051"
    context = request.context
    assert context["description"] == "Tela liviana para verano"
    assert context["product"]["facts"] == [{"field": "material", "value": "Algodón"}]
    assert [item["attribute_id"] for item in context["attributes"]] == [_MATERIAL, _FIT]
    assert _FIXED not in json.dumps(context)
    assert _FIXED_VARIATION not in json.dumps(context)
    assert context["output_template"] == {_MATERIAL: "", _FIT: ""}
    assert request.schema == {
        "type": "object",
        "properties": {
            _MATERIAL: {"type": "string"}, _FIT: {"type": "string"},
            "variant_attributes": {
                "type": "object", "properties": {
                    "v-1": {
                        "type": "object", "properties": {_VARIATION: {"type": "string"}},
                        "required": [_VARIATION], "additionalProperties": False,
                    },
                }, "required": ["v-1"], "additionalProperties": False,
            },
        },
        "required": [_MATERIAL, _FIT, "variant_attributes"],
        "additionalProperties": False,
    }
    assert "逐项" in request.prompt and "图片可见特征" in request.prompt
    assert "逐字原样返回" in request.prompt and "语义近义映射" in request.prompt
    # 产品必填属性与账号凭证不进入产品候选；变体维度只进入逐变体上下文。
    serialized = json.dumps(context, ensure_ascii=False)
    assert _REQUIRED not in serialized and context["variant_attributes"][0]["attributes"][0]["attribute_id"] == _VARIATION
    assert "acct-ml-001" not in serialized and "cred-ml-primary" not in serialized
    assert "credential_ref" not in serialized and "config_profile" not in serialized


def test_paris_leaf_is_verified_and_added_to_model_context(monkeypatch) -> None:
    tree = CategoryTreeResult("MLC1051", (
        CategoryTreeNode("LEAF-1", "Accesorios", "Moda > Accesorios", True),
    ))
    catalog = FakeCatalog(tree_result=tree)
    harness = Harness(catalog=catalog, inputs=FakeInputs(_snapshot(media=())), profile=_profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    ))
    observed: list[dict[str, Any]] = []

    def capture(self, context, media, product_candidates, variant_candidates, **kwargs):
        observed.append(context)
        return {"schema_version": "attribute-advisory.v1", "product_attributes": [],
                "variant_attributes": [], "conflicts": []}

    monkeypatch.setattr(ChannelOptionalAttributeService, "_run_paris_advisory", capture)
    account = _account(channel=Channel.PARIS)
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = harness.service.preview_evidence(account, context, "calzas-rojas", "rev-2", "MLC1051")
    harness.service.suggest(
        account, context, product_key="calzas-rojas", source_revision_id="rev-2",
        category_id="MLC1051", paris_category_id="LEAF-1",
        evidence_preview_id=preview["evidence_preview_id"], approved_evidence_ids=(),
    )

    assert catalog.tree_calls[0][1] == "MLC1051"
    assert observed[0]["paris_category_context"] == {
        "family_id": "MLC1051",
        "selected_leaf": {"category_id": "LEAF-1", "name": "Accesorios",
                          "official_path": "Moda > Accesorios"},
    }


@pytest.mark.parametrize("tree,leaf,reason", [
    (CategoryTreeResult("MLC9999", (CategoryTreeNode(
        "LEAF-1", "Accesorios", "Moda > Accesorios", True),)), "LEAF-1", "category_mismatch"),
    (CategoryTreeResult("MLC1051", (CategoryTreeNode(
        "LEAF-1", "Accesorios", "Moda > Accesorios", False),)), "LEAF-1", "leaf_mismatch"),
    (CategoryTreeResult("MLC1051", (CategoryTreeNode(
        "LEAF-1", "Accesorios", "Moda > Accesorios", True),)), "OTHER", "leaf_mismatch"),
])
def test_paris_leaf_requires_matching_selectable_official_tree(tree, leaf, reason):
    harness = Harness(catalog=FakeCatalog(tree_result=tree))
    with pytest.raises((InvalidArgumentError, InvalidStateError)) as exc:
        harness.suggest(account=_account(channel=Channel.PARIS), paris_category_id=leaf)
    assert exc.value.details.get("reason") == reason
    assert not harness.provider.calls


@pytest.mark.parametrize(
    ("color_domain", "color_labels", "expected", "locked"),
    [
        (("pink-light", "pink-dark"),
         (CategoryAttributeValueLabel("pink-light", "Rosado Claro"),
          CategoryAttributeValueLabel("pink-dark", "Rosado Oscuro")), "pink-dark", False),
        (("pink-light",),
         (CategoryAttributeValueLabel("pink-light", "Rosado Claro"),), None, False),
        (("pink-dark-a", "pink-dark-b"),
         (CategoryAttributeValueLabel("pink-dark-a", "Rosado Oscuro"),
          CategoryAttributeValueLabel("pink-dark-b", "Rosa Oscuro")), None, False),
        (("pink-light", "pink-dark"),
         (CategoryAttributeValueLabel("pink-light", "Rosado Claro"),
          CategoryAttributeValueLabel("pink-dark", "Rosado Oscuro")), "pink-dark", True),
    ],
)
def test_paris_model_no_evidence_stays_blank_for_explicit_variant_color(
        color_domain, color_labels, expected, locked):
    color = CategoryAttribute(
        "PARIS-COLOR-UUID", name="Color", required=True, value_type="list", allow_variations=True,
        domain=color_domain, value_labels=color_labels,
    )
    size = CategoryAttribute(
        "SIZE", name="Talla", required=True, value_type="list", allow_variations=True,
        domain=("M",), value_labels=(CategoryAttributeValueLabel("M", "M"),),
    )

    class ParisColorCatalog(FakeCatalog):
        def __init__(self):
            super().__init__(attributes=())

        def variant_attribute_schema(self, account, category_id):
            return AttributeSchemaResult(category_id=category_id, attributes=(color, size))

    model_blank = lambda aid: {
        "attribute_id": aid, "variant_key": "sku-pink", "value": "", "evidence_ids": [],
        "confidence": "none", "state": "blank", "blank_reason": "no_evidence",
    }
    harness = Harness(
        catalog=ParisColorCatalog(),
        inputs=FakeInputs(_snapshot(context={
            "product": {"product_key": "synthetic-pink", "facts": []},
            "variants": [{"variant_key": "sku-pink", "dimensions": {
                "color": "rosa_oscuro", "size": "M",
            }}],
        }, media=())),
        raw_text=json.dumps({
            "schema_version": "attribute-advisory.v1", "product_attributes": [],
            "variant_attributes": ([model_blank("SIZE")] if locked else
                                   [model_blank(color.attribute_id), model_blank("SIZE")]),
            "conflicts": [],
        }),
    )
    harness.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    account = _account(channel=Channel.PARIS)
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = harness.service.preview_evidence(
        account, context, "synthetic-pink", "rev-2", "MLC1051")
    result = harness.service.suggest(
        account, context, product_key="synthetic-pink", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
        locked_variant_attributes={"sku-pink": (color.attribute_id,)} if locked else None,
    )

    assert all(color.attribute_id not in dict(items)
               for _key, items in result.variant_attributes)
    reason = dict(dict(result.unfilled_variant_attributes)["sku-pink"])[color.attribute_id]
    assert reason == ("manual_value_locked" if locked else
                      "model_output_missing" if expected is not None else "no_evidence")
    if expected is not None and not locked:
        ledger = harness.provider.calls[0][0].context["evidence_ledger"]
        color_claims = [row for row in ledger if row["attribute_id"] == color.attribute_id
                        and row["variant_key"] == "sku-pink"]
        assert len(color_claims) == 1
        assert color_claims[0]["value_or_span"] == expected
    # The non-color SIZE claim causes a repair pass. It must not erase the
    # explicit model blank when the model repeats its blank response.
    assert len(harness.provider.calls) >= 2
    assert all("SIZE" not in dict(items) for _key, items in result.variant_attributes)


def test_paris_repeated_primary_color_uses_each_style_image_for_secondary_suggestion(monkeypatch):
    color = CategoryAttribute(
        "PARIS-COLOR-UUID", name="Color", required=True, value_type="list",
        allow_variations=True, allow_custom_value=False, domain=("red-id", "blue-id"),
        value_labels=(CategoryAttributeValueLabel("red-id", "Rojo"),
                      CategoryAttributeValueLabel("blue-id", "Azul")),
    )
    image_bytes = (b"synthetic-image-style-a", b"synthetic-image-style-b")
    variants, images, media = [], [], []
    for index, (style, image) in enumerate(zip(("style-a", "style-b"), image_bytes, strict=True)):
        key = f"sku-{index + 1}"
        image_id = hashlib.sha256(image).hexdigest()
        variants.append({"variant_key": key, "style_key": style, "style_name": style,
                         "dimensions": {"color": "Rojo", "size": "Talla Única"},
                         "image_id": image_id})
        images.append({"position": index + 1, "image_id": image_id, "variant_keys": [key]})
        media.append(AiRunMedia(image_id, "image/png", image_id, image))
    snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="hero-ready",
        context={"product": {"product_key": "synthetic", "product_name": "Alfombra",
                              "facts": []},
                 "variants": variants, "images": images},
        media=tuple(media),
    )

    class BoundColorInputs(FakeInputs):
        def __init__(self):
            text_context = {**snapshot.context, "images": []}
            text_context["variants"] = [
                {field: value for field, value in row.items() if field != "image_id"}
                for row in snapshot.context["variants"]
            ]
            self.snapshot = snapshot
            self.text_snapshot = OptionalAttributeInputSnapshot(
                source_revision_id="rev-2", hero_version_id="", context=text_context,
                media=(),
            )

        def load(self, context, **kwargs):
            return self.snapshot

        def load_text(self, context, **kwargs):
            return self.text_snapshot

    catalog = FakeCatalog(attributes=())
    catalog.variant_attribute_schema = lambda account, category_id: AttributeSchemaResult(
        category_id=category_id, attributes=(color,))
    harness = Harness(catalog=catalog, inputs=BoundColorInputs())
    harness.service._profile = _profile(
        prompt_version="channel_attributes_bound_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    class SecondaryColorProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            run_context = request.context
            rows = []
            for target in run_context["request"]["variant_attributes"]:
                key = target["variant_key"]
                if len(self.calls) in {1, 3}:
                    rows.append({"attribute_id": color.attribute_id, "variant_key": key,
                                 "value": "", "evidence_ids": [], "confidence": "none",
                                 "state": "blank", "blank_reason": "no_evidence"})
                else:
                    ref = next(item for item in run_context["visual_evidence"]
                               if item["attribute_id"] == color.attribute_id
                               and item["variant_key"] == key)
                    rows.append({"attribute_id": color.attribute_id, "variant_key": key,
                                 "value": "blue-id", "evidence_ids": [ref["evidence_id"]],
                                 "confidence": "medium", "state": "suggested", "blank_reason": ""})
            proposal = {"schema_version": "attribute-advisory.v1", "product_attributes": [],
                        "variant_attributes": rows, "conflicts": []}
            return ProviderTextResponse(raw_text=json.dumps(proposal))

    provider = SecondaryColorProvider()
    harness.service._ai = AiService(provider=provider)
    account = _account(channel=Channel.PARIS)
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = harness.service.preview_evidence(
        account, context, "synthetic", "rev-2", "MLC1051", hero_version_id="hero-ready")
    result = harness.service.suggest(
        account, context, product_key="synthetic", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(), hero_version_id="hero-ready",
    )

    assert preview["image_count"] == 2
    assert len(provider.calls) == 2
    run_context, repair_context = (request.context for request in provider.calls)
    assert run_context["paris_secondary_color_review"] is True
    assert "第二主色" in provider.calls[0].prompt
    assert "paris_secondary_color_baseline" in provider.calls[1].prompt
    assert len(provider.calls[0].media) == 2
    visual = run_context["visual_evidence"]
    assert {(row["variant_key"], row["attribute_id"]) for row in visual} == {
        ("sku-1", color.attribute_id), ("sku-2", color.attribute_id),
    }
    assert dict(dict(result.variant_attributes)["sku-1"])[color.attribute_id] == "blue-id"
    assert dict(dict(result.variant_attributes)["sku-2"])[color.attribute_id] == "blue-id"
    for context_row in (run_context, repair_context):
        assert {row["variant_key"]: row["paris_secondary_color_baseline"]
                for row in context_row["request"]["variant_attributes"]} == {
            "sku-1": {"value_id": "red-id", "label": "Rojo"},
            "sku-2": {"value_id": "red-id", "label": "Rojo"},
        }
    assert result.review_required_variant_attributes == (
        ("sku-1", (color.attribute_id,)), ("sku-2", (color.attribute_id,)),
    )

    locked_result = harness.service.suggest(
        account, context, product_key="synthetic", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(), hero_version_id="hero-ready",
        locked_variant_attributes={"sku-1": (color.attribute_id,)},
    )
    locked_context = provider.calls[-2].context
    assert {(row["variant_key"], row["attribute_id"])
            for row in locked_context["visual_evidence"]} == {("sku-2", color.attribute_id)}
    assert dict(dict(locked_result.variant_attributes)["sku-2"])[color.attribute_id] == "blue-id"
    assert dict(dict(locked_result.unfilled_variant_attributes)["sku-1"])[color.attribute_id] \
        == "manual_value_locked"


def test_paris_secondary_color_review_requires_more_than_one_non_size_style_group():
    from commerce_ops.application.channel.optional_attributes import (
        _paris_repeated_primary_color_values,
    )

    color = CategoryAttribute(
        "COLOR", name="Color", value_type="list", allow_variations=True,
        domain=("red-id", "blue-id"),
        value_labels=(CategoryAttributeValueLabel("red-id", "Rojo"),
                      CategoryAttributeValueLabel("blue-id", "Azul")),
    )
    claims = tuple(EvidenceClaim(
        f"ve-{key}", "COLOR", "Rojo", "dimensions.color", scope="variant",
        variant_key=key, source_type="current_attribute",
    ) for key in ("sku-s", "sku-m"))
    same_style_sizes = {"variants": [
        {"variant_key": "sku-s", "style_key": "style-a", "dimensions": {"size": "S"}},
        {"variant_key": "sku-m", "style_key": "style-a", "dimensions": {"size": "M"}},
    ]}
    distinct_styles = {"variants": [
        {"variant_key": "sku-s", "style_key": "style-a", "dimensions": {"size": "S"}},
        {"variant_key": "sku-m", "style_key": "style-b", "dimensions": {"size": "M"}},
    ]}

    assert _paris_repeated_primary_color_values(same_style_sizes, claims, (color,)) == {}
    assert _paris_repeated_primary_color_values(distinct_styles, claims, (color,)) == {
        ("COLOR", "variant", "sku-s"): "red-id",
        ("COLOR", "variant", "sku-m"): "red-id",
    }
    different_primary_claims = (
        claims[0], EvidenceClaim("ve-sku-m", "COLOR", "Azul", "dimensions.color",
                                 scope="variant", variant_key="sku-m",
                                 source_type="current_attribute"),
    )
    assert _paris_repeated_primary_color_values(
        distinct_styles, different_primary_claims, (color,)) == {}


def test_paris_approved_defaults_use_only_official_values_and_remain_reviewable():
    material = CategoryAttribute(
        "MATERIAL", name="Material", value_type="list", domain=("polyester-id", "cotton-id"),
        value_labels=(CategoryAttributeValueLabel("polyester-id", "Poliéster"),
                      CategoryAttributeValueLabel("cotton-id", "Algodón")),
    )
    washable = CategoryAttribute(
        "WASHABLE", name="Producto Lavable", value_type="list", domain=("yes-id", "no-id"),
        value_labels=(CategoryAttributeValueLabel("yes-id", "Sí"),
                      CategoryAttributeValueLabel("no-id", "No")),
    )
    origin = CategoryAttribute(
        "ORIGIN", name="Origen", value_type="list", domain=("imported-id", "local-id"),
        value_labels=(CategoryAttributeValueLabel("imported-id", "Importado"),
                      CategoryAttributeValueLabel("local-id", "Nacional")),
    )
    composition = CategoryAttribute(
        "COMPOSITION", name="Composición Material", value_type="string", allow_custom_value=True,
    )
    packaging = CategoryAttribute(
        "PACKAGING", name="Embalaje", value_type="text", allow_custom_value=True,
    )
    warranty = CategoryAttribute(
        "SUPPLIER_WARRANTY", name="Garantía Proveedor", value_type="string", allow_custom_value=True,
    )
    fabrication_country = CategoryAttribute(
        "FABRICATION_COUNTRY", name="País de Fabricación", value_type="list",
        domain=("cl",), value_labels=(CategoryAttributeValueLabel("cl", "Chile"),),
    )
    packaging_dimensions = CategoryAttribute(
        "PACKAGING_DIMENSIONS", name="Dimensiones del Embalaje", value_type="string",
        allow_custom_value=True,
    )
    numeric_warranty = CategoryAttribute(
        "WARRANTY_NUMBER", name="Garantía Proveedor", value_type="number_unit",
        allowed_units=("meses",),
    )
    unavailable_material = CategoryAttribute(
        "MATERIAL_NO_MATCH", name="Material", value_type="list", domain=("cotton-id",),
        value_labels=(CategoryAttributeValueLabel("cotton-id", "Algodón"),),
    )
    origin_country_text = CategoryAttribute(
        "ORIGIN_COUNTRY", name="País de Origen", value_type="string", allow_custom_value=True,
    )
    readonly_material = CategoryAttribute(
        "READONLY_MATERIAL", name="Material", value_type="string", allow_custom_value=True,
        read_only=True,
    )
    attrs = (material, washable, origin, composition, packaging, warranty,
             fabrication_country, packaging_dimensions, numeric_warranty,
             unavailable_material, origin_country_text, readonly_material)

    assert [_paris_policy_default_value(item) for item in attrs] == [
        "polyester-id", "no-id", "imported-id", "Poliéster",
        "Presentación del producto según las imágenes y la descripción", "6 meses",
        None, None, None, None, None, None,
    ]
    values: dict[str, str] = {}
    blank = {item.attribute_id: "no_evidence" for item in attrs}
    locked = {"COMPOSITION"}
    conflicts = {("WASHABLE", "product", None)}
    facts = [
        {"field": "informacion_desconocida", "value": "Conflicto de material: lana vs algodón"},
    ]
    defaults = _apply_paris_policy_defaults(
        attrs, values, blank, locked=locked, known_conflicts=conflicts,
        claims=(), facts=facts,
    )
    assert defaults == ("ORIGIN", "PACKAGING", "SUPPLIER_WARRANTY")
    assert values == {
        "ORIGIN": "imported-id",
        "PACKAGING": "Presentación del producto según las imágenes y la descripción",
        "SUPPLIER_WARRANTY": "6 meses",
    }
    assert blank == {
        "MATERIAL": "no_evidence", "WASHABLE": "no_evidence",
        "COMPOSITION": "no_evidence", "FABRICATION_COUNTRY": "no_evidence",
        "PACKAGING_DIMENSIONS": "no_evidence", "WARRANTY_NUMBER": "no_evidence",
        "MATERIAL_NO_MATCH": "no_evidence", "ORIGIN_COUNTRY": "no_evidence",
        "READONLY_MATERIAL": "no_evidence",
    }
    # An explicit, valid model value wins, while a formal placeholder is not
    # treated as evidence that blocks the user-approved default.
    existing_values = {"MATERIAL": "cotton-id"}
    assert _apply_paris_policy_defaults(
        (material,), existing_values, {}, locked=set(), known_conflicts=set(), claims=(),
        facts=({"field": "material", "value": "No especificado"},),
    ) == ()
    assert existing_values == {"MATERIAL": "cotton-id"}
    claim = EvidenceClaim(
        evidence_id="synthetic-evidence", attribute_id="MATERIAL", value="Algodón",
        label="Material: Algodón", scope="product", source_type="current_attribute",
    )
    claim_values: dict[str, str] = {}
    claim_blank = {"MATERIAL": "no_evidence"}
    assert _apply_paris_policy_defaults(
        (material,), claim_values, claim_blank, locked=set(), known_conflicts=set(),
        claims=(claim,), facts=(),
    ) == ()
    assert claim_values == {} and claim_blank == {"MATERIAL": "no_evidence"}
    public = OptionalAttributeSuggestion(
        attributes=tuple(values.items()), hero_version_id="hero", source_revision_id="rev",
        defaulted_attributes=defaults,
    ).to_public()
    assert public["defaulted_attributes"] == ["ORIGIN", "PACKAGING", "SUPPLIER_WARRANTY"]


@pytest.mark.parametrize("channel,expected_default", [
    (Channel.PARIS, "polyester-id"),
    (Channel.MERCADO_LIBRE, None),
])
def test_policy_defaults_are_paris_only_and_tagged_in_service_result(channel, expected_default):
    material = CategoryAttribute(
        "MATERIAL", name="Material", value_type="list", domain=("polyester-id", "cotton-id"),
        value_labels=(CategoryAttributeValueLabel("polyester-id", "Poliéster"),
                      CategoryAttributeValueLabel("cotton-id", "Algodón")),
    )
    variant_material = CategoryAttribute(
        "VARIANT_MATERIAL", name="Material", value_type="list", allow_variations=True,
        domain=("polyester-id", "cotton-id"),
        value_labels=(CategoryAttributeValueLabel("polyester-id", "Poliéster"),
                      CategoryAttributeValueLabel("cotton-id", "Algodón")),
    )

    class ParisPolicyCatalog(FakeCatalog):
        def variant_attribute_schema(self, account, category_id):
            return AttributeSchemaResult(category_id=category_id, attributes=(variant_material,))

    catalog = ParisPolicyCatalog(attributes=(material,))
    harness = Harness(
        catalog=catalog,
        inputs=FakeInputs(_snapshot(context={
            "product": {"product_key": "synthetic-textile", "facts": []},
            "variants": [{"variant_key": "v-1"}],
        }, media=())),
        raw_text=json.dumps({
            "schema_version": "attribute-advisory.v1",
            "product_attributes": [{
                "attribute_id": "MATERIAL", "value": "", "evidence_ids": [],
                "confidence": "none", "state": "blank", "blank_reason": "no_evidence",
            }],
            "variant_attributes": [{
                "attribute_id": "VARIANT_MATERIAL", "variant_key": "v-1", "value": "",
                "evidence_ids": [], "confidence": "none", "state": "blank",
                "blank_reason": "no_evidence",
            }],
            "conflicts": [],
        }),
    )
    harness.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    account = _account(channel=channel)
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = harness.service.preview_evidence(account, context, "synthetic-textile", "rev-2", "MLC1051")
    result = harness.service.suggest(
        account, context, product_key="synthetic-textile", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )
    values = dict(result.attributes)
    if expected_default is None:
        assert values == {}
        assert result.defaulted_attributes == ()
        assert result.defaulted_variant_attributes == ()
    else:
        assert values == {"MATERIAL": expected_default}
        assert result.defaulted_attributes == ("MATERIAL",)
        assert result.review_required_attributes == ("MATERIAL",)
        assert result.to_public()["defaulted_attributes"] == ["MATERIAL"]
        assert result.variant_attributes == (("v-1", (("VARIANT_MATERIAL", expected_default),)),)
        assert result.defaulted_variant_attributes == (("v-1", ("VARIANT_MATERIAL",)),)
        assert result.review_required_variant_attributes == (("v-1", ("VARIANT_MATERIAL",)),)
        assert result.to_public()["defaulted_variant_attributes"] == {
            "v-1": ["VARIANT_MATERIAL"],
        }


def test_empty_proposal_is_allowed_and_forbidden_fields_are_dropped() -> None:
    harness = Harness(raw_text=json.dumps({_MATERIAL: "", _FIT: "", _PRICE: "999999"}))
    result = harness.suggest()
    # 空字符串表示缺乏客观依据；统一 AI 层剥离价格字段 → 不产生价格决定。
    assert result.attributes == ()
    assert result.unfilled_attributes == (
        (_MATERIAL, "insufficient_evidence"), (_FIT, "insufficient_evidence"))
    assert harness.request().context["attributes"][0]["attribute_id"] == _MATERIAL


# ---------------------------------------------------------------------------
# 输出二次严格校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("proposal", "reason"),
    [
        ({"NOT-ALLOWED": "x", _MATERIAL: "Algodón", _FIT: "Regular"}, "unknown_attribute"),
        ({_REQUIRED: "x", _MATERIAL: "Algodón", _FIT: "Regular"}, "unknown_attribute"),
        ({_VARIATION: "x", _MATERIAL: "Algodón", _FIT: "Regular"}, "unknown_attribute"),
        ({_MATERIAL: "Algodón", _FIT: "Oversize"}, "invalid_suggestion"),
        ({_MATERIAL: "Algo\u0000dón", _FIT: "Regular"}, "invalid_suggestion"),
        ({_MATERIAL: "x" * (MAX_ATTRIBUTE_VALUE + 1), _FIT: "Regular"}, "invalid_suggestion"),
        ({_MATERIAL: "Algodón", _FIT: "Regular", "SALE_PRICE": "9990"}, "unknown_attribute"),
        ({_MATERIAL: "Algodón", _FIT: "Regular", "unit_cost": "5000"}, "unknown_attribute"),
    ],
)
def test_invalid_or_extra_proposals_are_handled_safely(proposal: dict[str, Any], reason: str) -> None:
    harness = Harness(raw_text=json.dumps(proposal))
    if reason == "unknown_attribute":
        with pytest.raises(InvalidArgumentError) as exc:
            harness.suggest()
        _reason(exc, reason)
    else:
        result = harness.suggest()
        if proposal.get(_FIT) == "Oversize":
            assert result.attributes == ((_MATERIAL, "Algodón"),)
        else:
            assert result.attributes == ((_FIT, "Regular"),)
        assert (_MATERIAL, "invalid_suggestion") in result.unfilled_attributes or \
            (_FIT, "invalid_suggestion") in result.unfilled_attributes


def test_missing_and_invalid_values_are_marked_without_swallowing_valid_items() -> None:
    harness = Harness(raw_text=json.dumps({_MATERIAL: "Algodón", _FIT: "Oversize"}))
    result = harness.suggest()
    assert result.attributes == ((_MATERIAL, "Algodón"),)
    assert result.unfilled_attributes == ((_FIT, "invalid_suggestion"),)

    direct = ChannelOptionalAttributeService._extract(
        {_MATERIAL: "Algodón"},
        (_catalog_attributes()[2], _catalog_attributes()[3]),
        _snapshot(),
    )
    assert direct.attributes == ((_MATERIAL, "Algodón"),)
    assert direct.unfilled_attributes == ((_FIT, "not_returned"),)


def test_variant_attributes_use_one_real_ai_run_and_keep_values_per_variant() -> None:
    attrs = (
        CategoryAttribute(attribute_id=_MATERIAL),
        CategoryAttribute(attribute_id=_FIT, domain=("Regular", "Slim")),
        CategoryAttribute(attribute_id=_VARIATION, allow_variations=True, domain=("Rojo", "Azul")),
    )
    context = _snapshot(context={
        "product": {"product_key": "calzas-rojas", "facts": []},
        "variants": [
            {"variant_key": "v-red", "image_id": _IMG_SHA, "dimensions": {"COLOR": "rojo"}},
            {"variant_key": "v-blue", "image_id": _IMG_SHA, "dimensions": {"COLOR": "azul"}},
        ],
        "images": [{"position": 1, "image_id": _IMG_SHA, "variant_keys": ["v-red", "v-blue"]}],
    })
    harness = Harness(
        raw_text=json.dumps({
            _MATERIAL: "Algodón", _FIT: "Regular",
            "variant_attributes": {
                "v-red": {_VARIATION: "Rojo"},
                "v-blue": {_VARIATION: "Azul"},
            },
        }),
        catalog=FakeCatalog(attributes=attrs), inputs=FakeInputs(context),
    )
    result = harness.suggest()
    assert result.variant_attributes == (
        ("v-red", ((_VARIATION, "Rojo"),)),
        ("v-blue", ((_VARIATION, "Azul"),)),
    )
    assert result.unfilled_variant_attributes == ()
    request = harness.request()
    assert request.schema["properties"]["variant_attributes"]["properties"]["v-red"]["required"] == [_VARIATION]
    assert request.context["variant_output_template"] == {
        "v-red": {_VARIATION: ""}, "v-blue": {_VARIATION: ""}}
    assert len(harness.provider.calls) == 1


def test_duplicate_variant_colors_are_preserved_for_existing_publish_validation() -> None:
    variant = CategoryAttribute(attribute_id="COLOR", allow_variations=True, domain=("Rojo", "Azul"))
    result = ChannelOptionalAttributeService._extract(
        {"variant_attributes": {
            "v-a": {"COLOR": " Rojo  "}, "v-b": {"COLOR": "Rojo"},
            "v-c": {"COLOR": "Azul"},
        }}, (), _snapshot(), (variant,), ("v-a", "v-b", "v-c"),
    )
    assert result.variant_attributes == (
        ("v-a", (("COLOR", "Rojo"),)),
        ("v-b", (("COLOR", "Rojo"),)),
        ("v-c", (("COLOR", "Azul"),)),
    )
    assert result.unfilled_variant_attributes == ()


def test_variant_keys_preserve_internal_spaces_without_normalizing_distinct_ids() -> None:
    keys = _variant_keys({"variants": [
        {"variant_key": "legacy black size M"},
        {"variant_key": "legacy-black-size-M"},
    ]})
    assert keys == ("legacy black size M", "legacy-black-size-M")


@pytest.mark.parametrize("key", [
    None, 7, "", "   ", " leading", "trailing ", "\tkey", "key\n", "key\x00", "key\x7f",
])
def test_variant_keys_reject_invalid_type_blank_control_and_outer_whitespace(key: object) -> None:
    with pytest.raises(InvalidStateError) as caught:
        _variant_keys({"variants": [{"variant_key": key}]})
    assert caught.value.details["field"] == "inputs"
    assert caught.value.details["reason"] == "invalid_variants"


def test_variant_keys_reject_exact_duplicates_with_internal_spaces() -> None:
    with pytest.raises(InvalidStateError) as caught:
        _variant_keys({"variants": [
            {"variant_key": "legacy black size M"},
            {"variant_key": "legacy black size M"},
        ]})
    assert caught.value.details["reason"] == "duplicate_variant"


def test_same_color_different_explicit_sizes_are_kept() -> None:
    attrs = (
        CategoryAttribute(attribute_id="COLOR", allow_variations=True, domain=("Rojo",)),
        CategoryAttribute(attribute_id="SIZE", allow_variations=True, domain=("S", "M")),
    )
    context = _snapshot(context={
        "variants": [
            {"variant_key": "v-s", "dimensions": {"size": "S"}},
            {"variant_key": "v-m", "dimensions": {"size": "M"}},
        ],
    })
    result = ChannelOptionalAttributeService._extract(
        {"variant_attributes": {
            # Both suggestions say S; the real dimensions must win, so both
            # same-color variants remain distinct.
            "v-s": {"COLOR": "Rojo", "SIZE": "S"},
            "v-m": {"COLOR": "Rojo", "SIZE": "S"},
        }}, (), context, attrs, ("v-s", "v-m"),
    )
    assert result.variant_attributes == (
        ("v-s", (("COLOR", "Rojo"), ("SIZE", "S"))),
        ("v-m", (("COLOR", "Rojo"), ("SIZE", "S"))),
    )
    assert result.unfilled_variant_attributes == ()


def test_same_color_different_suggested_sizes_are_kept_without_dimension_fact() -> None:
    attrs = (
        CategoryAttribute(attribute_id="COLOR", allow_variations=True, domain=("Rojo",)),
        CategoryAttribute(attribute_id="SIZE", allow_variations=True, domain=("S", "M")),
    )
    context = _snapshot(context={"variants": [
        {"variant_key": "v-s"}, {"variant_key": "v-m"},
    ]})
    result = ChannelOptionalAttributeService._extract(
        {"variant_attributes": {
            "v-s": {"COLOR": "Rojo", "SIZE": "S"},
            "v-m": {"COLOR": "Rojo", "SIZE": "M"},
        }}, (), context, attrs, ("v-s", "v-m"),
    )
    assert result.variant_attributes == (
        ("v-s", (("COLOR", "Rojo"), ("SIZE", "S"))),
        ("v-m", (("COLOR", "Rojo"), ("SIZE", "M"))),
    )
    assert result.unfilled_variant_attributes == ()


def test_custom_domain_value_is_allowed_when_schema_allows_it() -> None:
    custom = CategoryAttribute(
        attribute_id="PATTERN", domain=("Liso",), allow_custom_value=True,
    )
    result = ChannelOptionalAttributeService._extract(
        {"PATTERN": "Rayas"}, (custom,), _snapshot(),
    )
    assert result.attributes == (("PATTERN", "Rayas"),)
    assert result.unfilled_attributes == ()


def test_variant_invalid_domain_isolated_and_unknown_variant_or_field_rejected() -> None:
    attrs = (
        CategoryAttribute(attribute_id=_MATERIAL),
        CategoryAttribute(attribute_id=_VARIATION, allow_variations=True, domain=("Rojo", "Azul")),
    )
    context = _snapshot(context={
        "variants": [{"variant_key": "v-red", "image_id": _IMG_SHA}],
    })
    harness = Harness(
        raw_text=json.dumps({
            _MATERIAL: "Algodón",
            "variant_attributes": {"v-red": {_VARIATION: "Verde"}},
        }), catalog=FakeCatalog(attributes=attrs), inputs=FakeInputs(context),
    )
    result = harness.suggest()
    assert result.variant_attributes == ()
    assert result.unfilled_variant_attributes == (("v-red", ((_VARIATION, "invalid_suggestion"),)),)

    unknown_variant = Harness(
        raw_text=json.dumps({
            _MATERIAL: "Algodón", "variant_attributes": {
                "v-other": {_VARIATION: "Rojo"}, "v-red": {_VARIATION: "Rojo"},
            },
        }), catalog=FakeCatalog(attributes=attrs), inputs=FakeInputs(context),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        unknown_variant.suggest()
    assert exc.value.details.get("reason") == "unknown_variant"

    unknown_field = Harness(
        raw_text=json.dumps({
            _MATERIAL: "Algodón", "variant_attributes": {
                "v-red": {_VARIATION: "Rojo", "UNKNOWN": "x"},
            },
        }), catalog=FakeCatalog(attributes=attrs), inputs=FakeInputs(context),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        unknown_field.suggest()
    assert exc.value.details.get("reason") == "unknown_attribute"


def test_variant_color_allows_evidence_based_custom_text() -> None:
    attrs = (
        CategoryAttribute(attribute_id=_MATERIAL),
        CategoryAttribute(attribute_id="COLOR", allow_variations=True, domain=("Rojo", "Azul")),
    )
    context = _snapshot(context={"variants": [{"variant_key": "v-red", "image_id": _IMG_SHA}]})
    harness = Harness(
        raw_text=json.dumps({
            _MATERIAL: "Algodón",
            "variant_attributes": {"v-red": {"COLOR": "Rojo - guirnaldas"}},
        }), catalog=FakeCatalog(attributes=attrs), inputs=FakeInputs(context),
    )
    result = harness.suggest()
    assert result.variant_attributes == (("v-red", (("COLOR", "Rojo - guirnaldas"),)),)


@pytest.mark.parametrize(
    "key",
    ["price", "PRICE", "SALE_PRICE", "sale_price", "salePrice",
     "unit_cost", "unitCost", "inventory_status", "api_key", "supplier_token"],
)
def test_decision_or_sensitive_keys_are_rejected(key: str) -> None:
    assert is_decision_or_sensitive_key(key)


@pytest.mark.parametrize("key", ["material", "color_name", "MLC-MATERIAL", "subtotal", "model"])
def test_plain_keys_are_allowed(key: str) -> None:
    assert not is_decision_or_sensitive_key(key)


# ---------------------------------------------------------------------------
# 授权（Application 自身判定，先于任何 IO）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("capabilities", [(Capability.AI_INVOKE,), (Capability.READ,)])
def test_missing_capability_is_denied_before_any_io(
    capabilities: tuple[Capability, ...],
) -> None:
    harness = Harness(raw_text="{}")
    with pytest.raises(PermissionDeniedError):
        harness.service.suggest(
            _account(), _ctx(*capabilities),
            product_key="calzas-rojas", source_revision_id="rev-2",
            category_id="MLC1051",
        )
    assert harness.inputs.calls == []
    assert harness.catalog.calls == []
    assert harness.provider.calls == []


# ---------------------------------------------------------------------------
# 依赖边界 / 漂移
# ---------------------------------------------------------------------------


def test_projected_revision_drift_is_rejected() -> None:
    harness = Harness(
        raw_text="{}", inputs=FakeInputs(_snapshot(source_revision_id="rev-1")),
    )
    with pytest.raises(InvalidStateError) as exc:
        harness.suggest()
    assert exc.value.details.get("reason") == "revision_drift"
    assert harness.provider.calls == []


def test_projected_hero_drift_is_rejected() -> None:
    harness = Harness(
        raw_text="{}", inputs=FakeInputs(_snapshot(hero_version_id="hv-ready-1")),
    )
    with pytest.raises(InvalidStateError) as exc:
        harness.suggest(hero_version_id="hv-ready-2")
    assert exc.value.details.get("reason") == "hero_version_drift"
    assert harness.provider.calls == []


def test_input_dependency_failure_is_fail_closed() -> None:
    harness = Harness(inputs=FakeInputs(error=RuntimeError("boom")))
    with pytest.raises(ConfigurationError) as exc:
        harness.suggest()
    assert exc.value.details.get("reason") == "dependency_failure"
    assert harness.provider.calls == []


def test_adapter_state_error_is_propagated() -> None:
    harness = Harness(inputs=FakeInputs(error=InvalidStateError(
        "the hero image for an active variant is unavailable",
        details={"field": "media", "reason": "media_missing"},
    )))
    with pytest.raises(InvalidStateError) as exc:
        harness.suggest()
    assert exc.value.details.get("reason") == "media_missing"
    assert harness.provider.calls == []


def test_catalog_failures_are_stable() -> None:
    bad_type = Harness(catalog=FakeCatalog(result=object()))
    with pytest.raises(InvalidStateError) as exc:
        bad_type.suggest()
    assert exc.value.details.get("reason") == "invalid_result"

    mismatch = Harness(catalog=FakeCatalog(category_id="MLC9999"))
    with pytest.raises(InvalidStateError) as exc:
        mismatch.suggest()
    assert exc.value.details.get("reason") == "category_mismatch"

    duplicate = Harness(catalog=FakeCatalog(attributes=(
        CategoryAttribute(attribute_id=_MATERIAL), CategoryAttribute(attribute_id=_MATERIAL),
    )))
    with pytest.raises(InvalidStateError) as exc:
        duplicate.suggest()
    assert exc.value.details.get("reason") == "duplicate_attribute"

    failure = Harness(catalog=FakeCatalog(error=RuntimeError("boom")))
    with pytest.raises(ConfigurationError) as exc:
        failure.suggest()
    assert exc.value.details.get("reason") == "dependency_failure"


# ---------------------------------------------------------------------------
# provider 失败：稳定且不泄漏
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ProviderTimeoutError("timeout with secret detail"),
        ProviderTransportError("transport with secret detail"),
        ProviderCredentialError("credential with secret detail"),
        RuntimeError("unexpected secret detail"),
    ],
)
def test_provider_failure_is_stable_and_does_not_leak(error: Exception) -> None:
    harness = Harness(provider_error=error)
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    _reason(exc, "provider_unavailable")
    assert len(harness.provider.calls) == 1
    rendered = f"{exc.value!r} {exc.value} {exc.value.details}"
    assert "secret detail" not in rendered


def test_response_schema_failure_is_not_reported_as_provider_unavailable() -> None:
    harness = Harness(raw_text="[]")
    with pytest.raises(InvalidArgumentError) as exc:
        harness.suggest()
    _reason(exc, "model_output_invalid")
    assert len(harness.provider.calls) == 1
    assert "[]" not in f"{exc.value!r} {exc.value} {exc.value.details}"


# ---------------------------------------------------------------------------
# 构造期 / 输入校验
# ---------------------------------------------------------------------------


def test_description_length_is_bounded() -> None:
    harness = Harness(raw_text="{}")
    with pytest.raises(InvalidArgumentError):
        harness.suggest(description="x" * (MAX_DESCRIPTION + 1))


@pytest.mark.parametrize(
    "overrides",
    [
        {"ai": object()},
        {"profile": object()},
        {"catalog": object()},
        {"inputs": object()},
        {"run_id_factory": None},
        {"clock": None},
        {"timeout_seconds": 0},
    ],
)
def test_construction_rejects_non_conforming_dependencies(overrides: dict[str, Any]) -> None:
    kwargs: dict[str, Any] = {
        "ai": AiService(provider=RecordingProvider("{}")),
        "profile": _profile(),
        "catalog": FakeCatalog(),
        "inputs": FakeInputs(),
        "run_id_factory": lambda now: "ch-ai-0001",
        "clock": lambda: T0,
    }
    kwargs.update(overrides)
    with pytest.raises(InvalidArgumentError):
        ChannelOptionalAttributeService(**kwargs)


class ParisScopedCatalog(FakeCatalog):
    def __init__(self, *, overlap=False):
        super().__init__(category_id="family-test", attributes=(
            CategoryAttribute(attribute_id="material-test", name="Material", required=None),))
        self.overlap = overlap

    def variant_attribute_schema(self, account, category_id):
        return AttributeSchemaResult(category_id=category_id, retrieved_at=T0, attributes=(
            CategoryAttribute(attribute_id="material-test" if self.overlap else "color-test",
                              name="Color", required=None, allow_variations=True),))


def test_paris_ai_schema_combines_real_scopes_without_calling_model():
    harness = Harness(catalog=ParisScopedCatalog())
    schema = harness.service._suggestion_schema(_account(channel=Channel.PARIS), "family-test")
    assert [(a.attribute_id, a.allow_variations) for a in schema.attributes] == [
        ("material-test", False), ("color-test", True)]
    assert harness.provider.calls == []


def test_paris_ai_schema_rejects_ambiguous_scopes():
    harness = Harness(catalog=ParisScopedCatalog(overlap=True))
    with pytest.raises(InvalidStateError) as caught:
        harness.service._suggestion_schema(_account(channel=Channel.PARIS), "family-test")
    assert caught.value.details["reason"] == "ambiguous_scope"
    assert harness.provider.calls == []


class RetryableParisCatalog(ParisScopedCatalog):
    def __init__(self):
        super().__init__()
        self.variant_calls = 0
        self.variant_failures: list[Exception] = []

    def variant_attribute_schema(self, account, category_id):
        self.variant_calls += 1
        if self.variant_failures:
            raise self.variant_failures.pop(0)
        return super().variant_attribute_schema(account, category_id)


def _channel_unavailable() -> InvalidStateError:
    return InvalidStateError(
        "channel schema is temporarily unavailable",
        details={"field": "channel", "reason": "channel_unavailable"},
    )


def _paris_retry_harness() -> tuple[Harness, RetryableParisCatalog, ChannelAccount, ExecutionContext, str]:
    catalog = RetryableParisCatalog()
    harness = Harness(catalog=catalog, inputs=FakeInputs(_snapshot(media=())), raw_text=json.dumps({
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [{
            "attribute_id": "material-test", "value": "", "evidence_ids": [],
            "confidence": "none", "state": "blank", "blank_reason": "no_evidence",
        }],
        "variant_attributes": [{
            "attribute_id": "color-test", "variant_key": "v-1", "value": "",
            "evidence_ids": [], "confidence": "none", "state": "blank", "blank_reason": "no_evidence",
        }],
        "conflicts": [],
    }))
    harness.service._profile = _profile(
        prompt_version="channel_attributes_bound_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    account = _account(channel=Channel.PARIS)
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = harness.service.preview_evidence(
        account, context, "synthetic", "rev-2", "family-test", hero_version_id="hv-ready-2",
    )
    return harness, catalog, account, context, preview["evidence_preview_id"]


def test_paris_suggest_retries_one_transient_variant_schema_failure_without_repeating_model():
    baseline, _, baseline_account, baseline_context, baseline_preview_id = _paris_retry_harness()
    baseline.service.suggest(
        baseline_account, baseline_context, product_key="synthetic", source_revision_id="rev-2",
        category_id="family-test", hero_version_id="hv-ready-2",
        evidence_preview_id=baseline_preview_id, approved_evidence_ids=(),
    )
    expected_model_calls = len(baseline.provider.calls)

    harness, catalog, account, context, preview_id = _paris_retry_harness()
    calls_before_suggest = catalog.variant_calls
    catalog.variant_failures.append(_channel_unavailable())

    result = harness.service.suggest(
        account, context, product_key="synthetic", source_revision_id="rev-2",
        category_id="family-test", hero_version_id="hv-ready-2",
        evidence_preview_id=preview_id, approved_evidence_ids=(),
    )

    assert catalog.variant_calls - calls_before_suggest == 2
    assert len(harness.provider.calls) == expected_model_calls
    assert result.source_revision_id == "rev-2"


def test_paris_suggest_stops_after_one_retry_when_variant_schema_stays_unavailable():
    harness, catalog, account, context, preview_id = _paris_retry_harness()
    calls_before_suggest = catalog.variant_calls
    catalog.variant_failures.extend([_channel_unavailable(), _channel_unavailable()])

    with pytest.raises(InvalidStateError) as caught:
        harness.service.suggest(
            account, context, product_key="synthetic", source_revision_id="rev-2",
            category_id="family-test", hero_version_id="hv-ready-2",
            evidence_preview_id=preview_id, approved_evidence_ids=(),
        )

    assert caught.value.details == {"field": "channel", "reason": "channel_unavailable"}
    assert catalog.variant_calls - calls_before_suggest == 2
    assert harness.provider.calls == []


def test_paris_suggest_does_not_retry_invalid_variant_schema_failure():
    harness, catalog, account, context, preview_id = _paris_retry_harness()
    calls_before_suggest = catalog.variant_calls
    catalog.variant_failures.append(InvalidStateError(
        "invalid channel schema response",
        details={"field": "channel", "reason": "invalid_result"},
    ))

    with pytest.raises(InvalidStateError) as caught:
        harness.service.suggest(
            account, context, product_key="synthetic", source_revision_id="rev-2",
            category_id="family-test", hero_version_id="hv-ready-2",
            evidence_preview_id=preview_id, approved_evidence_ids=(),
        )

    assert caught.value.details["reason"] == "invalid_result"
    assert catalog.variant_calls - calls_before_suggest == 1
    assert harness.provider.calls == []


@pytest.mark.parametrize("error", [
    ConfigurationError("credentials unavailable", details={
        "field": "channel", "reason": "credential_unavailable",
    }),
    PermissionDeniedError("account is not authorized", details={
        "field": "channel", "reason": "forbidden",
    }),
])
def test_paris_suggest_does_not_retry_authentication_or_authorization_failures(error):
    harness, catalog, account, context, preview_id = _paris_retry_harness()
    calls_before_suggest = catalog.variant_calls
    catalog.variant_failures.append(error)

    with pytest.raises(type(error)):
        harness.service.suggest(
            account, context, product_key="synthetic", source_revision_id="rev-2",
            category_id="family-test", hero_version_id="hv-ready-2",
            evidence_preview_id=preview_id, approved_evidence_ids=(),
        )

    assert catalog.variant_calls - calls_before_suggest == 1
    assert harness.provider.calls == []


def test_non_paris_suggestion_schema_does_not_read_or_retry_variant_schema():
    catalog = RetryableParisCatalog()
    harness = Harness(catalog=catalog)

    schema = harness.service._suggestion_schema(_account(), "family-test")

    assert schema.category_id == "family-test"
    assert catalog.variant_calls == 0


def test_ml_user_product_hierarchy_is_projected_for_application_preview_and_locked_suggest():
    class UserProductCatalog(FakeCatalog):
        def check_account(self, account):
            return AccountCheckResult(ok=True, authorized=True, publishing_model="user_product")

    class TextInputs(FakeInputs):
        def load_text(self, context, **kwargs):
            return self.load(context, **kwargs)

    class HierarchyProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            refs = request.context["context_evidence"]
            product_rows = [{"attribute_id": item["attribute_id"], "value": "",
                "evidence_ids": [], "confidence": "none", "state": "blank",
                "blank_reason": "no_evidence"}
                for item in request.context["request"]["product_attributes"]]
            variant_rows = []
            for item in request.context["request"]["variant_attributes"]:
                aid, key = item["attribute_id"], item["variant_key"]
                scoped = lambda ref: any(
                    target["attribute_id"] == aid and target["scope"] == "variant"
                    and target["variant_key"] == key for target in ref["eligible_targets"]
                )
                if aid == "PATTERN_NAME":
                    ref = next(ref for ref in refs if ref["source_type"] == "variant_style_name"
                               and scoped(ref))
                    value = "Navideño" if key == "sku-a" else "Flores"
                elif aid in {"LENGTH", "WIDTH"}:
                    ref = next(ref for ref in refs if ref["source_type"] == "product_measurement"
                               and scoped(ref))
                    value = "35 cm" if aid == "LENGTH" else "55 cm"
                else:
                    ref, value = None, ""
                variant_rows.append({"attribute_id": aid, "variant_key": key,
                    "value": value, "evidence_ids": [ref["evidence_id"]] if ref else [],
                    "confidence": "medium" if ref else "none",
                    "state": "suggested" if ref else "blank",
                    "blank_reason": "" if ref else "no_evidence"})
            return ProviderTextResponse(raw_text=json.dumps({
                "schema_version": "attribute-advisory.v1", "product_attributes": product_rows,
                "variant_attributes": variant_rows, "conflicts": [],
            }))

    attributes = (
        CategoryAttribute("SALE_FORMAT", required=True, value_type="string",
                          hierarchy="CHILD_PK"),
        CategoryAttribute("UNITS_PER_PACK", required=True, value_type="string",
                          hierarchy="CHILD_DEPENDENT"),
        CategoryAttribute("PATTERN_NAME", required=True, value_type="string",
                          hierarchy="ITEM", allow_custom_value=True),
        CategoryAttribute("LENGTH", required=True, value_type="number_unit",
                          hierarchy="CHILD_PK", allowed_units=("cm",)),
        CategoryAttribute("WIDTH", required=True, value_type="number_unit",
                          hierarchy="CHILD_PK", allowed_units=("cm",)),
        CategoryAttribute("PARENT_PK", required=False, allow_variations=True,
                          hierarchy="PARENT_PK"),
        CategoryAttribute("READONLY_CHILD", required=True, read_only=True,
                          hierarchy="CHILD_PK"),
        CategoryAttribute("LEGACY_VARIANT", allow_variations=True),
        CategoryAttribute("LEGACY_PRODUCT", allow_variations=False),
    )
    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "calzas-rojas", "facts": [
                {"field": "medidas", "value": "35 x 55 cm"},
            ]},
            "variants": [
                {"variant_key": "sku-a", "style_name": "Árboles y regalos navideños"},
                {"variant_key": "sku-b", "style_name": "Flores"},
            ],
        }, media=(), source_description="private source text",
    ))
    catalog = UserProductCatalog(attributes=attributes)
    harness = Harness(catalog=catalog, inputs=inputs)
    harness.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    provider = HierarchyProvider()
    harness.service._ai = AiService(provider=provider)

    preview = harness.service.preview_evidence(
        _account(config_profile={"listing_type_id": "gold_special", "site_id": "MLC"}),
        _ctx(Capability.READ, Capability.AI_INVOKE), "calzas-rojas", "rev-2", "MLC1051",
    )
    account = _account(config_profile={"listing_type_id": "gold_special", "site_id": "MLC"})
    result = harness.service.suggest(
        account, _ctx(Capability.READ, Capability.AI_INVOKE), product_key="calzas-rojas",
        source_revision_id="rev-2", category_id="MLC1051",
        evidence_preview_id=preview["evidence_preview_id"], approved_evidence_ids=(),
        locked_variant_attributes={"sku-a": ("SALE_FORMAT", "UNITS_PER_PACK")},
    )

    request = provider.calls[0].context
    requested_by_variant = {}
    for item in request["request"]["variant_attributes"]:
        requested_by_variant.setdefault(item["variant_key"], set()).add(item["attribute_id"])
    assert requested_by_variant["sku-a"] == {
        "PATTERN_NAME", "LENGTH", "WIDTH", "LEGACY_VARIANT",
    }
    assert requested_by_variant["sku-b"] == {
        "PATTERN_NAME", "LENGTH", "WIDTH", "SALE_FORMAT", "UNITS_PER_PACK",
        "LEGACY_VARIANT",
    }
    assert "PARENT_PK" in {item["attribute_id"] for item in request["request"]["product_attributes"]}
    assert dict(dict(result.variant_attributes)["sku-a"]) == {
        "PATTERN_NAME": "Navideño", "LENGTH": "35 cm", "WIDTH": "55 cm",
    }
    assert dict(dict(result.unfilled_variant_attributes)["sku-a"]) == {
        "SALE_FORMAT": "manual_value_locked", "UNITS_PER_PACK": "manual_value_locked",
        "LEGACY_VARIANT": "no_evidence",
    }
    # Projection is AI-only; the catalog's official schema remains untouched.
    assert all(not item.allow_variations for item in catalog.attributes[:5])

    for invalid_locks in (
        {"unknown-sku": ("SALE_FORMAT",)},
        {"sku-a": ("PARENT_PK",)},
        {"sku-a": ("READONLY_CHILD",)},
        {"sku-a": ("UNKNOWN_ATTRIBUTE",)},
    ):
        before = len(provider.calls)
        with pytest.raises(InvalidArgumentError) as caught:
            harness.service.suggest(
                account, _ctx(Capability.READ, Capability.AI_INVOKE), product_key="calzas-rojas",
                source_revision_id="rev-2", category_id="MLC1051",
                evidence_preview_id=preview["evidence_preview_id"], approved_evidence_ids=(),
                locked_variant_attributes=invalid_locks,
            )
        assert caught.value.details["reason"] == "unknown_attribute"
        assert len(provider.calls) == before


def test_ml_legacy_account_keeps_child_hierarchy_as_product_and_rejects_variant_lock():
    class LegacyCatalog(FakeCatalog):
        def check_account(self, account):
            return AccountCheckResult(ok=True, authorized=True, publishing_model="legacy")

    class TextInputs(FakeInputs):
        def load_text(self, context, **kwargs):
            return self.load(context, **kwargs)

    attributes = (
        CategoryAttribute("CHILD_ONLY_PRODUCT", allow_variations=False, hierarchy="CHILD_PK"),
        CategoryAttribute("LEGACY_VARIANT", allow_variations=True),
        CategoryAttribute("LEGACY_PRODUCT", allow_variations=False),
    )
    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "calzas-rojas", "facts": []},
            "variants": [{"variant_key": "sku-a"}],
        }, media=(), source_description=None,
    ))
    harness = Harness(catalog=LegacyCatalog(attributes=attributes), inputs=inputs)
    harness.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    account = _account(config_profile={"listing_type_id": "gold_special", "site_id": "MLC"})
    schema = harness.service._suggestion_schema(_account(), "MLC1051")
    assert schema.attributes == attributes
    from commerce_ops.application.channel.optional_attributes import _optional_candidates, _variant_candidates
    assert _optional_candidates(schema, "MLC1051")[0].attribute_id == "CHILD_ONLY_PRODUCT"
    assert {item.attribute_id for item in _variant_candidates(schema, "MLC1051")} == {"LEGACY_VARIANT"}

    preview = harness.service.preview_evidence(
        account, _ctx(Capability.READ, Capability.AI_INVOKE), "calzas-rojas", "rev-2", "MLC1051",
    )
    with pytest.raises(InvalidArgumentError) as caught:
        harness.service.suggest(
            account, _ctx(Capability.READ, Capability.AI_INVOKE), product_key="calzas-rojas",
            source_revision_id="rev-2", category_id="MLC1051",
            evidence_preview_id=preview["evidence_preview_id"], approved_evidence_ids=(),
            locked_variant_attributes={"sku-a": ("CHILD_ONLY_PRODUCT",)},
        )
    assert caught.value.details["reason"] == "unknown_attribute"
    assert not harness.provider.calls


@pytest.mark.parametrize("check", [
    AccountCheckResult(ok=False, authorized=True, publishing_model="user_product"),
    AccountCheckResult(ok=True, authorized=False, publishing_model="user_product"),
    AccountCheckResult(ok=True, authorized=True, publishing_model=None),
])
def test_ml_account_model_check_failure_does_not_fall_back_to_legacy(check):
    class UnverifiedCatalog(FakeCatalog):
        def check_account(self, account):
            return check

    harness = Harness(catalog=UnverifiedCatalog(attributes=(
        CategoryAttribute("UP_CHILD", allow_variations=False, hierarchy="CHILD_PK"),
    )))
    with pytest.raises(InvalidStateError) as caught:
        harness.service._suggestion_schema(_account(), "MLC1051")
    assert caught.value.details["reason"] == "account_check_failed"


def test_ml_account_model_check_exception_is_reported_as_account_check_failed():
    class BrokenCatalog(FakeCatalog):
        def check_account(self, account):
            raise RuntimeError("do not expose service details")

    harness = Harness(catalog=BrokenCatalog())
    with pytest.raises(InvalidStateError) as caught:
        harness.service._suggestion_schema(_account(), "MLC1051")
    assert caught.value.details["reason"] == "account_check_failed"
    assert "service details" not in str(caught.value)


def test_paris_hierarchy_metadata_does_not_apply_ml_projection():
    class ParisHierarchyCatalog(FakeCatalog):
        def variant_attribute_schema(self, account, category_id):
            return AttributeSchemaResult(category_id=category_id, retrieved_at=T0, attributes=(
                CategoryAttribute("PARIS_CHILD", allow_variations=False, hierarchy="CHILD_PK"),
            ))

    catalog = ParisHierarchyCatalog(attributes=(
        CategoryAttribute("PARIS_PRODUCT", allow_variations=False),
    ))
    harness = Harness(catalog=catalog)
    schema = harness.service._suggestion_schema(_account(channel=Channel.PARIS), "MLC1051")
    assert [(item.attribute_id, item.allow_variations) for item in schema.attributes] == [
        ("PARIS_PRODUCT", False), ("PARIS_CHILD", False),
    ]


def test_official_names_help_ai_but_price_fields_are_excluded():
    from commerce_ops.application.channel.optional_attributes import (
        _optional_candidates, _request_attribute_metadata,
    )
    material = CategoryAttribute(attribute_id="uuid-material", name="Material", required=None)
    price = CategoryAttribute(attribute_id="uuid-price", name="Precio de venta", required=None)
    schema = AttributeSchemaResult(category_id="family-test", retrieved_at=T0,
                                   attributes=(material, price))
    assert _optional_candidates(schema, "family-test") == (material,)
    row = _request_attribute_metadata(material, include_required=True)
    assert row["name"] == "Material"
    assert row["required"] is None
