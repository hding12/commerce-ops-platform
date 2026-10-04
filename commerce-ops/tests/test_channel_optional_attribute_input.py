"""S7-01af 可选属性输入投影 Adapter 测试（无 IO / 无网络 / 无真实媒体）。

覆盖（代表性正反例，不做 fuzz；全部合成字节 / 假 Port）：

- 成功：全部**活动**变体（style 与 variant 均 active）从选定 hero 版本取主图，
  重复内容只读/只发一次且 context 保留变体关联；商品安全事实与图片顺序写入
  context；Revision/hero 身份回显。
- hero 选择：显式版本优先（READY/ARCHIVED）；未显式时确定性取最新 READY。
- 明确拒绝：Revision 漂移、Product 身份不一致、无活动变体、缺主图绑定、
  显式版本不存在/未批准/归属漂移、无 READY 版本、媒体缺失/形状违约、
  唯一主图超过既有 AI 上限（读媒体之前）、依赖未知异常。
- 构造期依赖形状校验。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any

import pytest

from commerce_ops.adapters.channel.media_blob_source import ContentAddressedMediaBlob
from commerce_ops.adapters.channel.optional_attribute_input import (
    ProductCoreOptionalAttributeInput,
)
from commerce_ops.application.channel.optional_attributes import (
    OptionalAttributeInputSnapshot,
)
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    Source,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
)
from commerce_ops.application.product.hero import HeroVersionBinding

UTC = dt.timezone.utc
T0 = dt.datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_IMG_A = b"synthetic-image-a"
_IMG_B = b"synthetic-image-b"
_SHA_A = _sha(_IMG_A)
_SHA_B = _sha(_IMG_B)


def _ctx() -> ExecutionContext:
    return ExecutionContext(
        actor="editor-1", source=Source.WEB,
        capabilities=frozenset({Capability.READ}),
    )


def _variant(variant_id: str, variant_key: str, *, status: str = "active") -> Any:
    return MediaWorkspaceVariantView(
        variant_id=variant_id,
        variant_key=variant_key,
        status=status,
        dimensions={"color": "Rojo"},
    )


def _view(
    *,
    product_key: str = "p-1",
    revision_id: str = "rev-2",
    variants: tuple[tuple[str, str, str], ...] = (
        ("st-1", "v-1", "active"), ("st-1", "v-2", "active"),
    ),
    style_status: str = "active",
    product_name: str = "Calzas Rojas",
    facts: tuple[tuple[str, str], ...] = (("material", "Algodón"),),
) -> MediaWorkspaceView:
    by_style: dict[str, list[Any]] = {}
    for style_key, variant_key, variant_status in variants:
        by_style.setdefault(style_key, []).append(
            _variant(f"{style_key}-{variant_key}-id", variant_key, status=variant_status)
        )
    styles = tuple(
        MediaWorkspaceStyleView(
            style_id=f"{style_key}-id",
            style_key=style_key,
            name="Estilo Principal",
            status=style_status,
            variants=tuple(items),
        )
        for style_key, items in by_style.items()
    )
    total = sum(len(style.variants) for style in styles)
    active = sum(
        1
        for style in styles
        if style.status == "active"
        for variant in style.variants
        if variant.status == "active"
    )
    return MediaWorkspaceView(
        product_key=product_key,
        product_name=product_name,
        product_status="active",
        product_type_key="calzas",
        revision_id=revision_id,
        revision_number=2,
        style_count=len(styles),
        variant_count=total,
        active_variant_count=active,
        styles=styles,
        product_facts=facts,
    )


def _hero(
    *,
    hero_version_id: str = "hv-ready-2",
    product_key: str = "p-1",
    status: HeroVersionStatus = HeroVersionStatus.READY,
    bindings: tuple[tuple[str, str], ...] = (("st-1-v-1-id", _SHA_A), ("st-1-v-2-id", _SHA_A)),
    created_at: dt.datetime = T0,
) -> HeroVersion:
    return HeroVersion(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=f"Version-{hero_version_id}",
        created_by="tester",
        created_at=created_at,
        status=status,
        bindings=tuple(HeroVersionBinding(variant_id, sha) for variant_id, sha in bindings),
    )


class FakeWorkspace:
    def __init__(self, view: object | None = None, error: Exception | None = None) -> None:
        self.view = view if view is not None else _view()
        self.error = error
        self.calls: list[tuple[str, Any]] = []

    def query(self, product_key: str, context: object) -> Any:
        self.calls.append((product_key, context))
        if self.error is not None:
            raise self.error
        return self.view


class FakeHeroes:
    def __init__(
        self,
        *,
        versions: tuple[HeroVersion, ...] = (),
        get_result: object | None = None,
        error: Exception | None = None,
    ) -> None:
        self.versions = versions
        self.get_result = get_result
        self.error = error
        self.list_calls: list[str] = []
        self.get_calls: list[str] = []

    def list(self, product_key: str) -> Any:
        self.list_calls.append(product_key)
        if self.error is not None:
            raise self.error
        return self.versions

    def get(self, hero_version_id: str) -> Any:
        self.get_calls.append(hero_version_id)
        if self.error is not None:
            raise self.error
        return self.get_result


class FakeMedia:
    def __init__(
        self, contents: dict[str, bytes] | None = None, error: Exception | None = None,
    ) -> None:
        self.contents = contents if contents is not None else {_SHA_A: _IMG_A, _SHA_B: _IMG_B}
        self.error = error
        self.calls: list[str] = []

    def read(self, *, media_id: str, sha256: str) -> Any:
        self.calls.append(sha256)
        if self.error is not None:
            raise self.error
        data = self.contents.get(sha256)
        if data is None:
            return None
        return ContentAddressedMediaBlob(
            media_id=media_id, sha256=sha256, mime_type="image/png", data=data,
        )


def _load(
    workspace: object | None = None,
    heroes: object | None = None,
    media: object | None = None,
    *,
    product_key: str = "p-1",
    source_revision_id: str = "rev-2",
    hero_version_id: str | None = None,
) -> OptionalAttributeInputSnapshot:
    adapter = ProductCoreOptionalAttributeInput(
        workspace=workspace if workspace is not None else FakeWorkspace(),
        heroes=heroes if heroes is not None else FakeHeroes(versions=(_hero(),)),
        media=media if media is not None else FakeMedia(),
    )
    return adapter.load(
        _ctx(),
        product_key=product_key,
        source_revision_id=source_revision_id,
        hero_version_id=hero_version_id,
    )


# ---------------------------------------------------------------------------
# 成功 / 去重 / 上下文
# ---------------------------------------------------------------------------


def test_success_dedupes_duplicate_hero_content_and_keeps_variant_links() -> None:
    snapshot = _load()

    assert snapshot.source_revision_id == "rev-2"
    assert snapshot.hero_version_id == "hv-ready-2"
    # 两个活动变体共享同一主图 → 只发一次。
    assert len(snapshot.media) == 1
    assert snapshot.media[0].media_id == _SHA_A
    assert snapshot.media[0].sha256 == _SHA_A
    context = dict(snapshot.context)
    assert context["product"]["facts"] == [{"field": "material", "value": "Algodón"}]
    assert [variant["variant_key"] for variant in context["variants"]] == ["v-1", "v-2"]
    assert context["images"] == [
        {"position": 1, "image_id": _SHA_A, "variant_keys": ["v-1", "v-2"]},
    ]


def test_distinct_hero_images_keep_media_and_images_position_order() -> None:
    heroes = FakeHeroes(versions=(_hero(bindings=(
        ("st-1-v-1-id", _SHA_A), ("st-1-v-2-id", _SHA_B),
    )),))
    snapshot = _load(heroes=heroes)
    assert [media.sha256 for media in snapshot.media] == [_SHA_A, _SHA_B]
    assert dict(snapshot.context)["images"] == [
        {"position": 1, "image_id": _SHA_A, "variant_keys": ["v-1"]},
        {"position": 2, "image_id": _SHA_B, "variant_keys": ["v-2"]},
    ]


def test_decision_and_sensitive_facts_are_filtered_before_context() -> None:
    """混合事实：复合决策键与凭证键必须在转为 field/value 列表前被过滤。"""
    snapshot = _load(workspace=FakeWorkspace(_view(facts=(
        ("material", "Algodón"),
        ("sale_price", "9990"),
        ("unit_cost", "5000"),
        ("api_key", "synthetic-value"),
        ("supplier_token", "synthetic-value"),
        ("color_name", "Rojo"),
    ))))
    facts = snapshot.context["product"]["facts"]
    assert [item["field"] for item in facts] == ["color_name", "material"]
    serialized = json.dumps(dict(snapshot.context), ensure_ascii=False)
    for leaked in ("sale_price", "unit_cost", "api_key", "supplier_token", "9990", "synthetic-value"):
        assert leaked not in serialized


def test_latest_ready_version_is_selected_and_explicit_version_wins() -> None:
    older = _hero(hero_version_id="hv-ready-1", created_at=T0, bindings=(
        ("st-1-v-1-id", _SHA_A), ("st-1-v-2-id", _SHA_A),
    ))
    newer = _hero(hero_version_id="hv-ready-2", created_at=T0 + dt.timedelta(days=1))
    snapshot = _load(heroes=FakeHeroes(versions=(older, newer)))
    assert snapshot.hero_version_id == "hv-ready-2"

    heroes = FakeHeroes(
        versions=(newer,), get_result=older,
    )
    snapshot = _load(heroes=heroes, hero_version_id="hv-ready-1")
    assert snapshot.hero_version_id == "hv-ready-1"
    assert heroes.get_calls == ["hv-ready-1"]


def test_draft_versions_never_win_implicit_selection() -> None:
    draft = _hero(hero_version_id="hv-draft-1", status=HeroVersionStatus.DRAFT)
    with pytest.raises(NotFoundError) as exc:
        _load(heroes=FakeHeroes(versions=(draft,)))
    assert exc.value.details.get("reason") == "hero_version_unavailable"


# ---------------------------------------------------------------------------
# 明确拒绝
# ---------------------------------------------------------------------------


def test_revision_drift_and_identity_mismatch_are_rejected() -> None:
    with pytest.raises(InvalidStateError) as exc:
        _load(source_revision_id="rev-1")
    assert exc.value.details.get("reason") == "revision_drift"

    with pytest.raises(InvalidStateError) as exc:
        _load(workspace=FakeWorkspace(_view(product_key="other")), product_key="p-1")
    assert exc.value.details.get("reason") == "product_key_mismatch"

    with pytest.raises(InvalidStateError) as exc:
        _load(workspace=FakeWorkspace(object()))
    assert exc.value.details.get("reason") == "workspace_invalid"


def test_no_active_variants_is_rejected() -> None:
    view = _view(variants=(("st-1", "v-1", "archived"),))
    with pytest.raises(InvalidStateError) as exc:
        _load(workspace=FakeWorkspace(view))
    assert exc.value.details.get("reason") == "no_active_variants"

    view = _view(style_status="archived")
    with pytest.raises(InvalidStateError) as exc:
        _load(workspace=FakeWorkspace(view))
    assert exc.value.details.get("reason") == "no_active_variants"


def test_missing_hero_binding_is_rejected() -> None:
    heroes = FakeHeroes(versions=(_hero(bindings=(("st-1-v-1-id", _SHA_A),)),))
    media = FakeMedia()
    with pytest.raises(InvalidStateError) as exc:
        _load(heroes=heroes, media=media)
    assert exc.value.details.get("reason") == "hero_binding_missing"
    assert media.calls == []


def test_explicit_hero_version_failures() -> None:
    with pytest.raises(NotFoundError) as exc:
        _load(heroes=FakeHeroes(get_result=None), hero_version_id="hv-1")
    assert exc.value.details.get("reason") == "hero_version_not_found"

    with pytest.raises(InvalidStateError) as exc:
        _load(heroes=FakeHeroes(get_result=object()), hero_version_id="hv-1")
    assert exc.value.details.get("reason") == "hero_version_invalid"

    with pytest.raises(InvalidStateError) as exc:
        _load(heroes=FakeHeroes(get_result=_hero(product_key="other")), hero_version_id="hv-1")
    assert exc.value.details.get("reason") == "hero_version_product_mismatch"

    draft = _hero(status=HeroVersionStatus.DRAFT)
    with pytest.raises(InvalidStateError) as exc:
        _load(heroes=FakeHeroes(get_result=draft), hero_version_id="hv-ready-2")
    assert exc.value.details.get("reason") == "hero_version_not_approved"


def test_missing_or_invalid_media_is_rejected() -> None:
    with pytest.raises(InvalidStateError) as exc:
        _load(media=FakeMedia(contents={}))
    assert exc.value.details.get("reason") == "media_missing"

    with pytest.raises(InvalidStateError) as exc:
        _load(media=FakeMedia(error=RuntimeError("boom")))
    assert exc.value.details.get("reason") == "dependency_failure"

    with pytest.raises(InvalidStateError) as exc:
        _load(media=FakeMedia(contents={_SHA_A: _IMG_B}))
    assert exc.value.details.get("reason") == "media_invalid"


def test_too_many_distinct_hero_images_fail_before_reading_media() -> None:
    variants = tuple(("st-1", f"v-{index}", "active") for index in range(65))
    bindings = tuple(
        (f"st-1-v-{index}-id", _sha(f"image-{index}".encode())) for index in range(65)
    )
    media = FakeMedia(contents={})
    with pytest.raises(InvalidArgumentError) as exc:
        _load(
            workspace=FakeWorkspace(_view(variants=variants)),
            heroes=FakeHeroes(versions=(_hero(bindings=bindings),)),
            media=media,
        )
    assert exc.value.details.get("reason") == "too_many_media"
    assert media.calls == []


def test_construction_rejects_non_conforming_dependencies() -> None:
    with pytest.raises(InvalidArgumentError):
        ProductCoreOptionalAttributeInput(workspace=object(), heroes=FakeHeroes(), media=FakeMedia())
    with pytest.raises(InvalidArgumentError):
        ProductCoreOptionalAttributeInput(workspace=FakeWorkspace(), heroes=object(), media=FakeMedia())
    with pytest.raises(InvalidArgumentError):
        ProductCoreOptionalAttributeInput(workspace=FakeWorkspace(), heroes=FakeHeroes(), media=object())


class FakeSourceDescriptions:
    def __init__(self, *, revision='rev-2', product_key='p-1'):
        from commerce_ops.application.product.source_description import SourceDescriptionView
        self.view = SourceDescriptionView(product_key, revision, '性别：女；材质：棉')
        self.calls = []

    def get(self, product_key, context):
        self.calls.append(product_key)
        return self.view


def test_text_input_keeps_source_private_and_never_reads_images():
    source = FakeSourceDescriptions()
    heroes, media = FakeHeroes(), FakeMedia()
    adapter = ProductCoreOptionalAttributeInput(
        workspace=FakeWorkspace(), heroes=heroes, media=media, source_descriptions=source)
    result = adapter.load_text(_ctx(), product_key='p-1', source_revision_id='rev-2')
    assert result.source_description == '性别：女；材质：棉'
    assert result.media == ()
    assert 'source_description' not in result.context
    assert '性别' not in json.dumps(dict(result.context), ensure_ascii=False)
    assert result.context['images'] == []
    assert all('image_id' not in row for row in result.context['variants'])
    assert source.calls == ['p-1']
    assert heroes.list_calls == [] and heroes.get_calls == []
    assert media.calls == []


@pytest.mark.parametrize('revision,product_key', [('rev-old', 'p-1'), ('rev-2', 'other')])
def test_text_input_rejects_source_revision_or_product_drift(revision, product_key):
    adapter = ProductCoreOptionalAttributeInput(
        workspace=FakeWorkspace(), heroes=FakeHeroes(), media=FakeMedia(),
        source_descriptions=FakeSourceDescriptions(revision=revision, product_key=product_key))
    with pytest.raises(InvalidStateError):
        adapter.load_text(_ctx(), product_key='p-1', source_revision_id='rev-2')


def test_text_input_permission_precedes_source_read():
    source = FakeSourceDescriptions()
    adapter = ProductCoreOptionalAttributeInput(
        workspace=FakeWorkspace(), heroes=FakeHeroes(), media=FakeMedia(), source_descriptions=source)
    context = ExecutionContext(actor='viewer', source=Source.WEB, capabilities=frozenset())
    from commerce_ops.application.contracts import PermissionDeniedError
    with pytest.raises(PermissionDeniedError):
        adapter.load_text(context, product_key='p-1', source_revision_id='rev-2')
    assert not source.calls
