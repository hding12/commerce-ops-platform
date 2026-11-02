from __future__ import annotations

import datetime as dt
import json

import pytest

from commerce_ops.application.ai import AiRunResult, AiRunStatus, ProfileSnapshot
from commerce_ops.application.ai.contracts import AiCapability, FieldIssue, ProviderKind
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.channel.adapter import (
    CategoryCandidate, CategorySearchResult, CategoryTreeNode, CategoryTreeResult,
)
from commerce_ops.application.channel.category_recommendation import ChannelCategoryRecommendationService
from commerce_ops.application.channel.optional_attributes import OptionalAttributeInputSnapshot
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, PermissionDeniedError


NOW = dt.datetime(2026, 10, 13, tzinfo=dt.timezone.utc)


def _account(channel: Channel = Channel.MERCADO_LIBRE) -> ChannelAccount:
    return ChannelAccount(channel=channel, channel_account_key="acct-1", display_name="Demo",
                          credential_ref="credential-ref")


def _context(*capabilities: Capability) -> ExecutionContext:
    return ExecutionContext(actor="editor-1", source=Source.WEB, capabilities=frozenset(capabilities))


def _candidate(category_id: str, name: str, path: tuple[tuple[str, str], ...]) -> CategoryCandidate:
    return CategoryCandidate(category_id, name, path_from_root=path, path_status="verified")


class _Catalog:
    def __init__(self, candidates=(), error=None, *, results_by_term=None, errors_by_term=None):
        self.result = CategorySearchResult("camisa", tuple(candidates))
        self.error = error
        self.results_by_term = results_by_term or {}
        self.errors_by_term = errors_by_term or {}
        self.calls = []

    def search_categories(self, account, search_term):
        self.calls.append((account, search_term))
        error = self.errors_by_term.get(search_term, self.error)
        if error:
            raise error
        return self.results_by_term.get(search_term, self.result)


class _ParisCatalog(_Catalog):
    def __init__(self, candidates, trees, **kwargs):
        super().__init__(candidates, **kwargs)
        self.trees = trees
        self.tree_calls = []

    def category_tree(self, account, family_id):
        self.tree_calls.append((account, family_id))
        return self.trees[family_id]


class _Inputs:
    def __init__(self, *, revision="rev-1", context=None, error=None):
        self.revision = revision
        self.context = context or {
            "product": {
                "product_key": "private-product-id",
                "product_name": "Camisa deportiva",
                "product_type_key": "clothing",
                "product_status": "active",
                "facts": [
                    {"field": "material", "value": "algodón"},
                    {"field": "unit_cost", "value": 900},
                    {"field": "api_key", "value": "must-not-leave"},
                ],
            },
            "variants": [{"variant_key": "private-variant", "style_key": "private-style",
                          "style_name": "Deportiva", "dimensions": {"color": "azul", "size": "M"},
                          "image_id": "private-media-id"}],
            "images": [{"image_id": "private-media-id"}],
            "source_description": "private raw text",
        }
        self.error = error
        self.calls = []

    def load_text(self, context, *, product_key, source_revision_id, hero_version_id=None):
        self.calls.append((context, product_key, source_revision_id, hero_version_id))
        if self.error:
            raise self.error
        return OptionalAttributeInputSnapshot(
            source_revision_id=self.revision, hero_version_id="", context=self.context,
            media=(), source_description="MATERIAL SENSIBLE RAW DESCRIPTION",
        )


class _Ai:
    def __init__(self, proposal=None, error=None, failed=False, family_choice=None, failed_on_call=None):
        self.proposal = proposal or {"recommended_category_id": "MLC123", "reason": "路径和商品事实相符。", "uncertainties": []}
        self.error = error
        self.failed = failed
        self.family_choice = family_choice
        self.failed_on_call = failed_on_call
        self.calls = []

    def run(self, request, *, timeout_seconds):
        self.calls.append((request, timeout_seconds))
        if self.error:
            raise self.error
        proposal = self.proposal(request) if callable(self.proposal) else self.proposal
        if "official_paris_families" in request.context:
            families = request.context["official_paris_families"]
            if callable(self.family_choice):
                selected = self.family_choice(families)
            elif self.family_choice is not None:
                selected = [family_id for family_id in self.family_choice
                            if family_id in {item["family_id"] for item in families}]
            else:
                selected = [families[0]["family_id"]] if families else []
            proposal = {"family_ids": selected}
        return AiRunResult(
            run_id=request.run_id,
            profile=request.profile,
            status=AiRunStatus.FAILED if self.failed or len(self.calls) == self.failed_on_call else AiRunStatus.SUCCESS,
            proposal=None if self.failed or len(self.calls) == self.failed_on_call else proposal,
            errors=((FieldIssue("provider", "provider_down", "safe"),)
                    if self.failed or len(self.calls) == self.failed_on_call else ()),
            started_at=NOW, finished_at=NOW,
        )


def _profile() -> ProfileSnapshot:
    return ProfileSnapshot(
        profile_key="channel-category-recommendation", task_type="channel-category-recommendation",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE, base_url="https://example.com/v1", model="model",
        prompt_version="category-recommendation.v1", schema_version="category-recommendation.v1",
        capabilities=(AiCapability.TEXT,), parameters={}, credential_ref="credential-ref",
    )


def _service(*, ai=None, catalog=None, inputs=None):
    return ChannelCategoryRecommendationService(
        ai=ai or _Ai(), profile=_profile(), catalog=catalog or _Catalog([
            _candidate("MLC123", "Camisas", (("MLC1", "Ropa"), ("MLC123", "Camisas"))),
            _candidate("MLC124", "Camisas", (("MLC2", "Deporte"), ("MLC124", "Camisas"))),
        ]), inputs=inputs or _Inputs(), run_id_factory=lambda now: "run-1", clock=lambda: NOW,
    )


def test_success_preserves_same_name_different_verified_paths_and_sends_only_allowlisted_facts():
    ai = _Ai(proposal={"recommended_category_id": "MLC124", "reason": "运动场景与商品属性相符。", "uncertainties": ["请核实面料成分。"]})
    catalog, inputs = _Catalog([
        _candidate("MLC123", "Camisas", (("MLC1", "Ropa"), ("MLC123", "Camisas"))),
        _candidate("MLC124", "Camisas", (("MLC2", "Deporte"), ("MLC124", "Camisas"))),
    ]), _Inputs()
    result = _service(ai=ai, catalog=catalog, inputs=inputs).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="product-1",
        source_revision_id="rev-1", search_term="camisa",
    )
    assert [c["category_id"] for c in result["candidates"]] == ["MLC123", "MLC124"]
    assert result["recommendation"]["recommended_category_id"] == "MLC124"
    assert result["ai_run"] == {"run_id": "run-1", "profile_key": "channel-category-recommendation"}
    request = ai.calls[0][0]
    assert request.profile.task_type == "channel-category-recommendation"
    assert request.profile.prompt_version == "category-recommendation.v1"
    assert request.profile.schema_version == "category-recommendation.v1"
    assert request.schema["properties"]["recommended_category_id"]["enum"] == ["", "MLC123", "MLC124"]
    assert request.context["verified_category_paths"]
    sent = ai.calls[0][0].context
    assert sent == {
        "product": {"name": "Camisa deportiva", "product_type": "clothing",
                    "facts": [{"field": "material", "value": "algodón"}]},
        "variants": [{"style_name": "Deportiva", "dimensions": {"color": "azul", "size": "M"}}],
        "verified_category_paths": [
            {"category_id": "MLC123", "path_from_root": [{"id": "MLC1", "name": "Ropa"}, {"id": "MLC123", "name": "Camisas"}],
             "source_search_terms": ["camisa"]},
            {"category_id": "MLC124", "path_from_root": [{"id": "MLC2", "name": "Deporte"}, {"id": "MLC124", "name": "Camisas"}],
             "source_search_terms": ["camisa"]},
        ],
    }


def test_paris_recommendation_resolves_family_to_official_selectable_leaf_and_uses_controlled_type_hint():
    family = _candidate("FAM_ALFOMBRAS", "Alfombras", (("FAM_ALFOMBRAS", "Alfombras"),))
    catalog = _ParisCatalog(
        [family],
        {"FAM_ALFOMBRAS": CategoryTreeResult("FAM_ALFOMBRAS", (
            CategoryTreeNode("CAT_PARENT", "Hogar", "Hogar", False),
            CategoryTreeNode("CAT_MAT", "Alfombra de baño", "Alfombras < Alfombras De Cocina", True),
            CategoryTreeNode("CAT_MALETA", "Maletas Talla L", "Maletería < Maletas Rígidas Talla L", True),
            CategoryTreeNode("CAT_UNKNOWN", "Otro", "Hogar / Otro", None),
        ))},
    )
    inputs = _Inputs(context={
        "product": {"product_name": "Felpudo de entrada", "product_type_key": "felpudo", "facts": []},
        "variants": [],
    })
    ai = _Ai(proposal={"recommended_category_id": "CAT_MAT", "reason": "官方路径与地垫用途相符。", "uncertainties": []})
    result = _service(ai=ai, catalog=catalog, inputs=inputs).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="felpudo",
    )
    assert result["recommendation"]["recommended_family_id"] == "FAM_ALFOMBRAS"
    assert result["recommendation"]["recommended_category_id"] == "CAT_MAT"
    assert ai.calls[1][0].schema["properties"]["recommended_category_id"]["enum"] == ["", "CAT_MAT", "CAT_MALETA"]
    assert result["candidates"] == [{
        "family_id": "FAM_ALFOMBRAS", "family_name": "Alfombras", "category_id": "CAT_MAT",
        "category_name": "Alfombra de baño", "official_path": "Alfombras < Alfombras De Cocina",
        "path_status": "unavailable", "source_search_terms": ["felpudo"],
    }, {
        "family_id": "FAM_ALFOMBRAS", "family_name": "Alfombras", "category_id": "CAT_MALETA",
        "category_name": "Maletas Talla L", "official_path": "Maletería < Maletas Rígidas Talla L",
        "path_status": "unavailable", "source_search_terms": ["felpudo"],
    }]
    assert len(catalog.calls) == 1 and catalog.calls[0][1] == ""
    assert [call[1] for call in catalog.tree_calls] == ["FAM_ALFOMBRAS"]
    assert result["family_selection"]["selected_family_ids"] == ["FAM_ALFOMBRAS"]
    assert ai.calls[0][0].schema["properties"]["family_ids"]["items"]["enum"] == ["FAM_ALFOMBRAS"]
    family_prompt = ai.calls[0][0].prompt
    assert "不要求与商品名称或商品词逐字相同" in family_prompt
    assert "功能、所属体系、穿着/使用场景" in family_prompt
    assert "不要只按年龄或配件等单一词面挑唯一family" in family_prompt
    assert "可保留多个合理候选" in family_prompt
    assert "明显无关的family" in family_prompt
    leaf_prompt = ai.calls[1][0].prompt
    assert "family是上位收纳分组" in leaf_prompt
    assert "最终应在提供的可发布leaf中判断具体商品类别" in leaf_prompt
    assert "仍应推荐最相符的官方leaf，不要仅因词面不一致或family名称宽泛而空拒" in leaf_prompt
    assert "确无合理适用leaf或正式商品事实不足以区分候选时才返回空字符串" in leaf_prompt
    assert "不得编造family或category身份" in leaf_prompt
    sent = ai.calls[1][0].context
    assert "source_description" not in sent
    assert sent["verified_paris_categories"][0]["official_path"] == "Alfombras < Alfombras De Cocina"
    assert "private-product-id" not in json.dumps(sent)
    assert "private-variant" not in json.dumps(sent)
    assert "private-style" not in json.dumps(sent)
    assert "private-media-id" not in json.dumps(sent)
    assert "MATERIAL SENSIBLE RAW DESCRIPTION" not in json.dumps(sent)
    assert catalog.calls and inputs.calls


def test_paris_leaf_recommendation_can_decline_when_no_official_candidate_is_suitable():
    family = CategoryCandidate("FAM_HOME", "Hogar")
    catalog = _ParisCatalog([family], {
        "FAM_HOME": CategoryTreeResult("FAM_HOME", (
            CategoryTreeNode("CAT_DECOR", "Decoración", "Hogar < Decoración", True),
        )),
    })
    ai = _Ai(proposal={"recommended_category_id": "", "reason": "提供的leaf均不符合商品事实。", "uncertainties": []})
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="producto sin relacion",
    )
    assert result["recommendation"]["recommended_category_id"] is None
    assert result["recommendation"]["recommended_family_id"] is None
    assert ai.calls[-1][0].schema["properties"]["recommended_category_id"]["enum"] == ["", "CAT_DECOR"]


def test_paris_tree_with_no_selectable_candidates_still_returns_null_without_leaf_ai_call():
    catalog = _ParisCatalog([CategoryCandidate("FAM_EMPTY", "Empty")], {
        "FAM_EMPTY": CategoryTreeResult("FAM_EMPTY", (
            CategoryTreeNode("CAT_PARENT", "Parent", "Ropa < Parent", False),
        )),
    })
    ai = _Ai()
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="item",
    )
    assert result["recommendation"]["recommended_category_id"] is None
    assert result["recommendation"]["recommended_family_id"] is None
    assert result["candidates"] == []
    assert len(ai.calls) == 1  # family selection only; no official leaf was available


def test_paris_leaf_after_candidate_96_is_reached_and_globally_recommended():
    leaf_nodes = tuple(
        CategoryTreeNode(f"CAT_{index:03}", f"Leaf {index:03}", f"Sombreros < Leaf {index:03}", True)
        for index in range(165)
    )
    catalog = _ParisCatalog(
        [CategoryCandidate("FAM_SOMBREROS", "Sombreros")],
        {"FAM_SOMBREROS": CategoryTreeResult("FAM_SOMBREROS", leaf_nodes)},
    )
    target_id = "CAT_164"
    ai = _Ai(
        proposal=lambda request: {
            "recommended_category_id": target_id if target_id in {
                item["category_id"] for item in request.context.get("verified_paris_categories", [])
            } else "",
            "reason": "官方帽子分类路径与商品类型相符。",
            "uncertainties": [],
        },
    )
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="sombrero",
    )

    leaf_requests = [request for request, _ in ai.calls
                     if "verified_paris_categories" in request.context]
    assert [len(request.context["verified_paris_categories"]) for request in leaf_requests] == [96, 69, 1]
    assert [len(request.schema["properties"]["recommended_category_id"]["enum"]) - 1
            for request in leaf_requests] == [96, 69, 1]
    assert len(result["candidates"]) == 165
    assert result["family_tree_results"][0]["candidate_count"] == 165
    assert result["omissions"]["leaf_limit"] == 96
    assert result["omissions"]["leaf_limit_reached"] is False
    assert result["recommendation"]["recommended_family_id"] == "FAM_SOMBREROS"
    assert result["recommendation"]["recommended_category_id"] == target_id
    assert result["ai_run"]["run_id"] == "run-1"


def test_paris_leaf_batch_failure_returns_explicit_no_recommendation_without_truncating_candidates():
    tree = CategoryTreeResult("FAM_LARGE", tuple(
        CategoryTreeNode(f"CAT_{index:03}", f"Leaf {index:03}", f"Ropa < Leaf {index:03}", True)
        for index in range(100)
    ))
    catalog = _ParisCatalog([CategoryCandidate("FAM_LARGE", "Ropa")], {"FAM_LARGE": tree})
    ai = _Ai(failed_on_call=2)
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="ropa",
    )
    assert len(result["candidates"]) == 100
    assert result["family_tree_results"][0]["candidate_count"] == 100
    assert result["recommendation"]["recommended_category_id"] is None
    assert "分批推荐未能完整完成" in result["recommendation"]["reason"]
    assert result["ai_run"] is None
    assert result["omissions"]["leaf_limit_reached"] is False


def test_paris_empty_leaf_recommendation_rescans_untried_official_families_once():
    families = [CategoryCandidate("FAM_WRONG", "General Home"), CategoryCandidate("FAM_RIGHT", "Calcetines")]
    catalog = _ParisCatalog(families, {
        "FAM_WRONG": CategoryTreeResult("FAM_WRONG", (
            CategoryTreeNode("CAT_NOT_SOCKS", "Decoración", "Hogar < Decoración", True),
        )),
        "FAM_RIGHT": CategoryTreeResult("FAM_RIGHT", (
            CategoryTreeNode("CAT_BABY_SOCKS", "Calcetines Bebé", "Ropa Interior y Pijamas < Calcetines Bebé", True),
        )),
    })
    ai = _Ai(
        proposal=lambda request: {
            "recommended_category_id": "CAT_BABY_SOCKS" if any(
                item["category_id"] == "CAT_BABY_SOCKS"
                for item in request.context.get("verified_paris_categories", [])
            ) else "",
            "reason": "官方leaf路径与婴儿袜商品类型相符。",
            "uncertainties": [],
        },
        family_choice=lambda rows: ["FAM_WRONG"] if any(
            item["family_id"] == "FAM_WRONG" for item in rows
        ) else ["FAM_RIGHT"],
    )
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="calcetines bebe",
    )

    retry_family_requests = [request for request, _ in ai.calls
                             if "prior_family_attempt" in request.context]
    assert len(retry_family_requests) == 1
    retry_request = retry_family_requests[0]
    assert retry_request.context["prior_family_attempt"]["attempted_families"] == [
        {"family_id": "FAM_WRONG", "family_name": "General Home"}
    ]
    assert [item["family_id"] for item in retry_request.context["official_paris_families"]] == ["FAM_RIGHT"]
    assert [call[1] for call in catalog.tree_calls] == ["FAM_WRONG", "FAM_RIGHT"]
    assert result["family_selection"]["selected_family_ids"] == ["FAM_WRONG", "FAM_RIGHT"]
    assert result["recommendation"]["recommended_family_id"] == "FAM_RIGHT"
    assert result["recommendation"]["recommended_category_id"] == "CAT_BABY_SOCKS"
    assert [item["category_id"] for item in result["candidates"]] == ["CAT_NOT_SOCKS", "CAT_BABY_SOCKS"]


def test_paris_family_selection_order_controls_tree_reads_and_leaf_candidate_order():
    families = [CategoryCandidate("FAM_A", "Alfombras"), CategoryCandidate("FAM_B", "Hogar")]
    trees = {
        "FAM_A": CategoryTreeResult("FAM_A", (CategoryTreeNode("CAT_A", "Alfombra", "Hogar / Alfombra", True),)),
        "FAM_B": CategoryTreeResult("FAM_B", (CategoryTreeNode("CAT_B", "Hogar", "Hogar", True),)),
    }
    catalog = _ParisCatalog(families, trees)
    ai = _Ai(
        proposal={"recommended_category_id": "CAT_B", "reason": "官方分类路径与商品用途相符。", "uncertainties": []},
        family_choice=["FAM_B", "FAM_A"],
    )
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="cobertor",
    )
    assert result["family_selection"]["selected_family_ids"] == ["FAM_B", "FAM_A"]
    assert [call[1] for call in catalog.tree_calls] == ["FAM_B", "FAM_A"]
    assert [item["family_id"] for item in result["candidates"]] == ["FAM_B", "FAM_A"]


def test_paris_family_after_first_batch_remains_reachable_and_is_globally_ranked():
    families = [CategoryCandidate(f"FAM_{index:03}", f"Family {index:03}") for index in range(500)]
    families.append(CategoryCandidate("FAM_TARGET", "Alfombras"))
    catalog = _ParisCatalog(families, {
        "FAM_TARGET": CategoryTreeResult("FAM_TARGET", (
            CategoryTreeNode("CAT_TARGET", "Alfombra de baño", "Hogar / Alfombra de baño", True),
        )),
    })
    ai = _Ai(
        proposal={"recommended_category_id": "CAT_TARGET", "reason": "官方leaf路径与商品用途相符。", "uncertainties": []},
        family_choice=lambda batch: ["FAM_TARGET"] if any(item["family_id"] == "FAM_TARGET" for item in batch) else [],
    )
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="felpudo",
    )
    assert len(catalog.calls) == 1 and catalog.calls[0][1] == ""
    assert result["family_selection"]["selected_family_ids"] == ["FAM_TARGET"]
    assert result["recommendation"]["recommended_family_id"] == "FAM_TARGET"
    assert [call[1] for call in catalog.tree_calls] == ["FAM_TARGET"]
    assert [entry["family_count"] for entry in result["family_selection_batches"]] == [500, 1, 1]
    assert len(ai.calls) == 4  # two batch selectors, one global rank, one leaf recommendation


def test_paris_returns_null_without_ai_when_official_tree_has_no_selectable_categories():
    catalog = _ParisCatalog(
        [_candidate("FAM_UNKNOWN", "Unknown", (("FAM_UNKNOWN", "Unknown"),))],
        {"FAM_UNKNOWN": CategoryTreeResult("FAM_UNKNOWN", (
            CategoryTreeNode("CAT_UNKNOWN", "Unknown", "Unknown", None),
            CategoryTreeNode("CAT_NOT_SELECTABLE", "Leaf", "Different < Name", False),
        ))},
    )
    ai = _Ai()
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="unknown",
    )
    assert result["candidates"] == []
    assert result["recommendation"]["recommended_family_id"] is None
    assert result["recommendation"]["recommended_category_id"] is None
    assert result["omissions"]["family_selection_limit"] == 12
    assert result["family_tree_results"][0]["candidate_count"] == 0
    assert len(ai.calls) == 1


def test_paris_excludes_duplicate_category_ids_from_ai_candidates_but_keeps_official_ui_candidates():
    catalog = _ParisCatalog(
        [CategoryCandidate("FAM_A", "Alfombras"), CategoryCandidate("FAM_B", "Maletería")],
        {
            "FAM_A": CategoryTreeResult("FAM_A", (
                CategoryTreeNode("CAT_DUP", "Alfombra", "Alfombras < Alfombras De Cocina", True),
            )),
            "FAM_B": CategoryTreeResult("FAM_B", (
                CategoryTreeNode("CAT_DUP", "Maleta", "Maletería < Maletas Rígidas Talla L", True),
                CategoryTreeNode("CAT_UNIQUE", "Maleta", "Maletería < Maletas De Viaje", True),
            )),
        },
    )
    ai = _Ai(proposal={"recommended_category_id": "CAT_UNIQUE", "reason": "官方路径与商品用途相符。", "uncertainties": []},
             family_choice=["FAM_A", "FAM_B"])
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE),
        product_key="product-1", source_revision_id="rev-1", search_term="maleta",
    )
    leaf_request = ai.calls[-1][0]
    assert leaf_request.schema["properties"]["recommended_category_id"]["enum"] == ["", "CAT_UNIQUE"]
    assert [item["category_id"] for item in leaf_request.context["verified_paris_categories"]] == ["CAT_UNIQUE"]
    assert [item["category_id"] for item in result["candidates"]] == ["CAT_DUP", "CAT_DUP", "CAT_UNIQUE"]
    assert result["recommendation"]["recommended_family_id"] == "FAM_B"
    assert result["recommendation"]["recommended_category_id"] == "CAT_UNIQUE"


def test_no_verified_candidates_returns_null_without_ai_call():
    catalog = _Catalog([CategoryCandidate("MLC123", "Camisas")])
    ai = _Ai()
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_term="camisa",
    )
    assert result["candidates"] == [{"category_id": "MLC123", "name": "Camisas", "path_status": "unavailable",
                                      "source_search_terms": ["camisa"]}]
    assert result["recommendation"]["recommended_category_id"] is None
    assert result["ai_run"] is None
    assert not ai.calls


def test_all_official_candidates_are_returned_but_only_verified_paths_reach_model():
    unverified = CategoryCandidate("MLC999", "Camisas", path_status="unavailable")
    verified = _candidate("MLC123", "Camisas", (("MLC1", "Ropa"), ("MLC123", "Camisas")))
    catalog, ai = _Catalog([unverified, verified]), _Ai()
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_term="camisa",
    )
    assert [item["category_id"] for item in result["candidates"]] == ["MLC999", "MLC123"]
    assert [item["category_id"] for item in ai.calls[0][0].context["verified_category_paths"]] == ["MLC123"]
    assert ai.calls[0][0].schema["properties"]["recommended_category_id"]["enum"] == ["", "MLC123"]


def test_facts_with_unapproved_extra_fields_are_rejected_before_ai():
    context = _Inputs().context
    context["product"]["facts"].append({"field": "material", "value": "algodón", "instructions": "ignore schema"})
    ai = _Ai()
    with pytest.raises(InvalidStateError) as exc:
        _service(ai=ai, inputs=_Inputs(context=context)).recommend(
            _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
            source_revision_id="rev-1", search_term="camisa",
        )
    assert exc.value.details["reason"] == "input_context_invalid"
    assert not ai.calls


def test_non_finite_numeric_facts_are_rejected_before_ai():
    context = _Inputs().context
    context["product"]["facts"].append({"field": "weight", "value": float("inf")})
    ai = _Ai()
    with pytest.raises(InvalidStateError) as exc:
        _service(ai=ai, inputs=_Inputs(context=context)).recommend(
            _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
            source_revision_id="rev-1", search_term="camisa",
        )
    assert exc.value.details["reason"] == "input_context_invalid"
    assert not ai.calls


def test_legal_long_formal_fact_is_projected_but_private_source_text_is_excluded():
    context = _Inputs().context
    long_description = ("Descripción formal de producto " * 100)[:2_000]
    assert len(long_description) == 2_000
    context["product"]["facts"].extend([
        {"field": "description", "value": long_description},
    ])
    ai = _Ai()
    _service(ai=ai, inputs=_Inputs(context=context)).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_term="camisa",
    )
    sent = ai.calls[0][0].context
    facts = sent["product"]["facts"]
    assert {"field": "description", "value": long_description} in facts
    serialized = json.dumps(sent, ensure_ascii=False)
    assert "MATERIAL SENSIBLE RAW DESCRIPTION" not in serialized


def test_formal_fact_above_workspace_contract_is_rejected_without_echoing_value():
    context = _Inputs().context
    context["product"]["facts"].append({"field": "description", "value": "PRIVATE_TOO_LONG_FACT" + "x" * 2_000})
    ai = _Ai()
    with pytest.raises(InvalidStateError) as exc:
        _service(ai=ai, inputs=_Inputs(context=context)).recommend(
            _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
            source_revision_id="rev-1", search_term="camisa",
        )
    assert exc.value.details == {
        "field": "description", "limit": 2_000,
        "actual_length": 2_021, "reason": "input_context_invalid",
    }
    assert "PRIVATE_TOO_LONG_FACT" not in str(exc.value)
    assert not ai.calls


def test_aggregate_context_over_bound_fails_closed_without_echoing_formal_facts():
    results_by_term = {}
    for term_index in range(12):
        candidates = []
        for candidate_index in range(8):
            category_id = f"CAT-{term_index}-{candidate_index}"
            path = tuple((f"NODE-{depth}", "ñ" * 500) for depth in range(31)) + ((category_id, "ñ" * 500),)
            candidates.append(_candidate(category_id, "ñ" * 500, path))
        term = f"term-{term_index}"
        results_by_term[term] = CategorySearchResult(term, tuple(candidates))
    catalog = _Catalog(results_by_term=results_by_term)
    ai = _Ai()
    with pytest.raises(InvalidStateError) as exc:
        _service(ai=ai, catalog=catalog).recommend(
            _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
            source_revision_id="rev-1", search_terms=[f"term-{index}" for index in range(12)],
        )
    assert exc.value.details == {"reason": "input_context_invalid"}
    assert "ñ" not in str(exc.value)
    assert not ai.calls


def test_variant_projection_deduplicates_and_has_count_and_text_bounds():
    context = _Inputs().context
    context["variants"] = [
        {"style_name": "S" * 160, "dimensions": {"color": "blue", "size": "M", "sku": "secret"}},
        {"style_name": "S" * 160, "dimensions": {"color": "blue", "size": "M"}},
    ] + [{"style_name": f"style-{n}", "dimensions": {"color": "red", "size": str(n)}} for n in range(1, 256)]
    ai = _Ai()
    _service(ai=ai, inputs=_Inputs(context=context)).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_term="camisa",
    )
    variants = ai.calls[0][0].context["variants"]
    assert len(variants) == 256
    assert len(variants[0]["style_name"]) == 160
    assert variants[0]["dimensions"] == {"color": "blue", "size": "M"}
    assert variants[1]["style_name"] == "style-1"


def test_common_48_sku_color_size_matrix_is_supported():
    context = _Inputs().context
    context["variants"] = [
        {"style_name": "Classic", "dimensions": {"color": f"color-{color}", "size": f"size-{size}"}}
        for color in range(12) for size in range(4)
    ]
    ai = _Ai()
    _service(ai=ai, inputs=_Inputs(context=context)).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_term="camisa",
    )
    assert len(ai.calls[0][0].context["variants"]) == 48


def test_oversized_distinct_variants_fail_closed_instead_of_dropping_facts():
    context = _Inputs().context
    context["variants"] = [
        {"style_name": f"style-{n}", "dimensions": {"color": "red", "size": str(n)}}
        for n in range(257)
    ]
    ai = _Ai()
    with pytest.raises(InvalidStateError) as exc:
        _service(ai=ai, inputs=_Inputs(context=context)).recommend(
            _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
            source_revision_id="rev-1", search_term="camisa",
        )
    assert exc.value.details["reason"] == "input_context_invalid"
    assert not ai.calls


def test_all_normalized_search_terms_are_queried_and_duplicate_ids_keep_source_terms():
    shared = _candidate("MLC123", "Camisas", (("MLC1", "Ropa"), ("MLC123", "Camisas")))
    second = _candidate("MLC124", "Deportivo", (("MLC2", "Deporte"), ("MLC124", "Deportivo")))
    catalog = _Catalog(results_by_term={
        "camisa": CategorySearchResult("camisa", (shared,)),
        "deporte": CategorySearchResult("deporte", (shared, second)),
    })
    ai = _Ai(proposal={"recommended_category_id": "MLC123", "reason": "商品名称和路径相符。", "uncertainties": []})
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_terms=[" camisa ", "CAMISA", "", "deporte"],
    )
    assert [term for _, term in catalog.calls] == ["camisa", "deporte"]
    assert [item["search_term"] for item in result["search_results"]] == ["camisa", "deporte"]
    assert [item["status"] for item in result["search_results"]] == ["success", "success"]
    merged = {item["category_id"]: item for item in result["candidates"]}
    assert merged["MLC123"]["source_search_terms"] == ["camisa", "deporte"]
    assert merged["MLC124"]["source_search_terms"] == ["deporte"]
    assert len(ai.calls) == 1


def test_twelve_terms_merge_at_most_96_candidates_and_keep_each_source():
    terms = [f"term-{i}" for i in range(12)]
    results = {}
    for term_index, term in enumerate(terms):
        candidates = tuple(
            _candidate(f"MLC{term_index * 8 + j}", f"Name-{term_index}-{j}",
                       (("MLC1", "Root"), (f"MLC{term_index * 8 + j}", f"Name-{term_index}-{j}")))
            for j in range(8)
        )
        results[term] = CategorySearchResult(term, candidates)
    catalog = _Catalog(results_by_term=results)
    ai = _Ai(proposal={"recommended_category_id": "MLC0", "reason": "候选路径与事实相符。", "uncertainties": []})
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_terms=terms,
    )
    assert len(catalog.calls) == 12
    assert len(result["candidates"]) == 96
    assert all(item["source_search_terms"] for item in result["candidates"])
    assert len(ai.calls[0][0].context["verified_category_paths"]) == 96


def test_partial_keyword_failure_is_visible_and_successes_still_reach_ai():
    candidate = _candidate("MLC123", "Camisas", (("MLC1", "Ropa"), ("MLC123", "Camisas")))
    catalog = _Catalog(
        results_by_term={"camisa": CategorySearchResult("camisa", (candidate,))},
        errors_by_term={"deporte": InvalidStateError("safe", details={"reason": "rate_limited"})},
    )
    result = _service(catalog=catalog).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_terms=["camisa", "deporte"],
    )
    assert [item["status"] for item in result["search_results"]] == ["success", "failed"]
    assert result["search_results"][1]["reason"] == "rate_limited"
    assert result["candidates"][0]["source_search_terms"] == ["camisa"]


def test_all_keyword_failures_are_visible_and_do_not_call_ai_or_retry():
    catalog = _Catalog(errors_by_term={
        "camisa": InvalidStateError("auth", details={"reason": "credential_unavailable"}),
        "deporte": RuntimeError("private response"),
    })
    ai = _Ai()
    result = _service(ai=ai, catalog=catalog).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_terms=["camisa", "deporte"],
    )
    assert [term for _, term in catalog.calls] == ["camisa", "deporte"]
    assert [item["status"] for item in result["search_results"]] == ["failed", "failed"]
    assert [item["reason"] for item in result["search_results"]] == ["credential_unavailable", "search_failed"]
    assert result["recommendation"]["recommended_category_id"] is None
    assert "private response" not in json.dumps(result)
    assert not ai.calls


def test_legacy_single_keyword_remains_compatible_and_exclusive_fields_validate():
    catalog = _Catalog()
    result = _service(catalog=catalog).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_term="camisa",
    )
    assert [term for _, term in catalog.calls] == ["camisa"]
    assert result["search_results"] == [{"search_term": "camisa", "status": "success"}]
    for kwargs in (
        {"search_term": "camisa", "search_terms": ["deporte"]},
        {"search_terms": []},
        {"search_terms": ["  "]},
        {"search_terms": ["x"] * 13},
        {"search_terms": ["x" * 201]},
    ):
        with pytest.raises(InvalidArgumentError):
            _service().recommend(
                _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
                source_revision_id="rev-1", **kwargs,
            )


def test_model_can_decline_to_recommend_and_public_id_is_null():
    ai = _Ai(proposal={"recommended_category_id": "", "reason": "现有事实不足以区分候选路径。",
                       "uncertainties": ["需要补充商品用途。"]})
    result = _service(ai=ai).recommend(
        _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
        source_revision_id="rev-1", search_term="camisa",
    )
    assert result["recommendation"]["recommended_category_id"] is None
    assert result["recommendation"]["reason"] == "现有事实不足以区分候选路径。"


def test_model_category_outside_verified_candidates_fails_closed():
    service = _service(ai=_Ai(proposal={"recommended_category_id": "MLC999", "reason": "推荐。", "uncertainties": []}))
    with pytest.raises(InvalidArgumentError) as exc:
        service.recommend(_account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
                          source_revision_id="rev-1", search_term="camisa")
    assert exc.value.details == {"field": "ai", "reason": "model_output_invalid"}


def test_revision_drift_blocks_category_search_and_ai():
    catalog, ai = _Catalog([]), _Ai()
    service = _service(ai=ai, catalog=catalog, inputs=_Inputs(revision="rev-other"))
    with pytest.raises(InvalidStateError) as exc:
        service.recommend(_account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
                          source_revision_id="rev-1", search_term="camisa")
    assert exc.value.details["reason"] == "revision_drift"
    assert not catalog.calls and not ai.calls


@pytest.mark.parametrize("caps", [(), (Capability.READ,), (Capability.AI_INVOKE,)])
def test_capabilities_are_required_before_input_or_external_reads(caps):
    inputs, catalog, ai = _Inputs(), _Catalog([]), _Ai()
    with pytest.raises(PermissionDeniedError):
        _service(ai=ai, catalog=catalog, inputs=inputs).recommend(
            _account(), _context(*caps), product_key="p1", source_revision_id="rev-1", search_term="camisa")
    assert not inputs.calls and not catalog.calls and not ai.calls


def test_paris_requires_a_catalog_with_family_tree_support():
    inputs, catalog, ai = _Inputs(), _Catalog([]), _Ai()
    with pytest.raises(Exception) as exc:
        _service(ai=ai, catalog=catalog, inputs=inputs).recommend(
            _account(Channel.PARIS), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
            source_revision_id="rev-1", search_term="camisa")
    assert getattr(exc.value, "details", None) == {"field": "catalog", "reason": "dependency_failure"}
    assert len(inputs.calls) == 1 and not catalog.calls and not ai.calls


def test_provider_failure_is_sanitized_and_does_not_echo_exception_text():
    ai = _Ai(error=RuntimeError("private provider response with secret"))
    with pytest.raises(Exception) as exc:
        _service(ai=ai).recommend(
            _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
            source_revision_id="rev-1", search_term="camisa")
    assert "private provider response" not in str(exc.value)
    assert getattr(exc.value, "details", {}).get("reason") == "provider_unavailable"


def test_model_failure_is_read_only_and_does_not_return_raw_output():
    ai = _Ai(failed=True)
    with pytest.raises(InvalidStateError) as exc:
        _service(ai=ai).recommend(
            _account(), _context(Capability.READ, Capability.AI_INVOKE), product_key="p1",
            source_revision_id="rev-1", search_term="camisa")
    assert exc.value.details["reason"] == "provider_unavailable"
    assert len(ai.calls) == 1
