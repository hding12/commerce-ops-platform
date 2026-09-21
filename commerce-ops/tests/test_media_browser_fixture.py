"""S4-03C 媒体浏览器 fixture 低层定向测试（内存合成；不启动真实网络）。

范围与边界：

- 只测试 ``tests/support/media_browser_fixture.py``（合成 fixture）与真实媒体
  API/页面在 fixture 组合下的可观察行为；fixture 全部状态在内存中，商品内容为
  合成西语、图片为可解码合成 bytes，**不读取/写入任何数据根 / secrets / 正式
  状态 / 真实图片，不启动真实网络**（TestClient = ASGI 进程内）。
- 覆盖验收项：初始公开形状（1 Product / 1 Style / 3 活动 Variant / 每 Variant
  ≥3 有序详情图 / Gallery 多素材 / READY Hero + 可创建 DRAFT）、图片可解码、
  详情图 move / replace_at / set_ordered / apply_source_to_all 后的 Revision 与
  顺序持久化、替换上传链路、幂等 / 冲突（同键同载荷 → 同结果；同键不同载荷 →
  拒绝；source Revision 不匹配 → conflict）、fail-next 单次失败且零状态变化、
  Hero create / bind / promote / clone / archive / rename / delete、loopback-only
  与 demo 身份注入边界、控制端点不进正式 ``create_app``。
- 页面 / API 行为涉及 Web 时使用正式 ``create_app`` + 冻结媒体 Router；HTML /
  JSON 断言只作为低层验证（真实浏览器验收属 fixture 的人工验收场景）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import pathlib
import sys
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from commerce_ops.application.contracts import (
    ConflictError,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from commerce_ops.application.media.detail_service import (
    DetailMediaAction,
    DetailMediaApplyStatus,
    DetailMediaCommand,
)
from commerce_ops.application.media.gallery_service import (
    GalleryUploadCommand,
)
from commerce_ops.application.media.hero_service import (
    HeroMutationAction,
    HeroMutationCommand,
)
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceView,
)
from commerce_ops.application.product.hero import HeroVersionBinding
from commerce_ops.web import X_AUTHENTICATED_USER, create_app
from commerce_ops.web.api.media_detail import DetailMediaActionService
from commerce_ops.web.api.media_gallery import (
    GalleryQueryService,
    GalleryUploadService,
)
from commerce_ops.web.api.media_hero import HeroQueryProtocol
from commerce_ops.web.api.media_hero_actions import HeroMutationActionService
from commerce_ops.web.api.media_workspace import WorkspaceQueryProtocol
from core.v2 import MediaRef

# ---------------------------------------------------------------------------
# fixture 装载（tests/support 非包：文件路径 + sys.modules 注册加载）
# ---------------------------------------------------------------------------

_FIXTURE_FILE = pathlib.Path(__file__).resolve().parent / "support" / \
    "media_browser_fixture.py"
_SPEC = importlib.util.spec_from_file_location("media_browser_fixture",
                                               _FIXTURE_FILE)
assert _SPEC is not None and _SPEC.loader is not None
fixture = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = fixture
_SPEC.loader.exec_module(fixture)

KEY = fixture.FIXTURE_PRODUCT_KEY
ACTIVE_VARIANTS = ("v-1001", "v-1002", "v-1003")
SECRET = "s4-03c-media-browser-fixture-test-secret-0123456789abcdef"


# =================================================================== helpers


def new_composition() -> Any:
    return fixture.FixtureComposition()


def bob_ctx(idempotency_key: str = "fixture-req-0001") -> ExecutionContext:
    return fixture.demo_context(actor="bob", idempotency_key=idempotency_key)


def alice_ctx(idempotency_key: str = "fixture-req-read-0001") -> ExecutionContext:
    return fixture.demo_context(actor="alice", idempotency_key=idempotency_key)


def workspace_view(comp: Any) -> MediaWorkspaceView:
    return comp.workspace_query.query(KEY, alice_ctx())


def current_source(comp: Any) -> tuple[str, int]:
    revision = comp.state.revision(KEY)
    assert revision is not None
    return revision


def detail_command(
    action: DetailMediaAction,
    *,
    source: tuple[str, int],
    key: str,
    actor: str = "bob",
    **payload: Any,
) -> DetailMediaCommand:
    revision_id, revision_number = source
    return DetailMediaCommand(
        action=action,
        context=fixture.demo_context(actor=actor, idempotency_key=key),
        product_key=KEY,
        source_revision_id=revision_id,
        source_revision_number=revision_number,
        mutation_id=f"detail-mutation-{key}",
        new_revision_id=f"detail-revision-{key}",
        **payload,
    )


def hero_command(
    action: HeroMutationAction,
    *,
    version_id: str,
    key: str,
    actor: str = "bob",
    **payload: Any,
) -> HeroMutationCommand:
    return HeroMutationCommand(
        action=action,
        context=fixture.demo_context(actor=actor, idempotency_key=key),
        product_key=KEY,
        hero_version_id=version_id,
        mutation_id=f"hero-mutation-{key}",
        **payload,
    )


def variant_of(view: MediaWorkspaceView, variant_id: str) -> Any:
    for style in view.styles:
        for variant in style.variants:
            if variant.variant_id == variant_id:
                return variant
    raise AssertionError(f"variant {variant_id} missing from workspace view")


def detail_shas_of(view: MediaWorkspaceView, variant_id: str) -> list[str]:
    return [item.sha256 for item in variant_of(view, variant_id).detail_media]


def new_png_bytes(*, rgb: tuple[int, int, int] = (90, 120, 180),
                  width: int = 900, height: int = 1200) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), tuple(rgb)).save(buffer, format="PNG")
    return buffer.getvalue()


# ======================================================= 初始公开形状与可解码性


def test_fixture_seed_public_shape_and_bundle_protocols() -> None:
    comp = new_composition()
    bundle = comp.bundle()
    # 六字段结构 conform 各 Router 模块 runtime Protocol。
    assert isinstance(bundle.detail_action, DetailMediaActionService)
    assert isinstance(bundle.gallery_upload, GalleryUploadService)
    assert isinstance(bundle.gallery_query, GalleryQueryService)
    assert isinstance(bundle.hero_query, HeroQueryProtocol)
    assert isinstance(bundle.hero_mutation, HeroMutationActionService)
    assert isinstance(bundle.workspace_query, WorkspaceQueryProtocol)

    view = workspace_view(comp)
    # 1 Product / 1 活动 Style / 3 活动 Variant；合成西语商品内容。
    assert view.product_key == KEY
    assert view.product_name == "Calzas rojas de compresión"
    assert view.product_status == "active"
    assert view.product_type_key == "calzas-deportivas"
    assert view.style_count == 1
    assert view.variant_count == 3
    assert view.active_variant_count == 3
    assert view.revision_id == fixture.SEED_REVISION_ID
    assert view.revision_number == fixture.SEED_REVISION_NUMBER
    assert view.styles[0].name == "Estándar"
    assert [v.variant_id for v in view.styles[0].variants] == list(
        ACTIVE_VARIANTS)

    # 每 Variant ≥3 张有序详情图；filename 来自 Gallery 登记（与展示一致）。
    for variant_id in ACTIVE_VARIANTS:
        variant = variant_of(view, variant_id)
        shas = detail_shas_of(view, variant_id)
        assert len(shas) >= 3
        assert len(shas) == len(set(shas))
        for item in variant.detail_media:
            assert item.filename is not None

    # Gallery 素材多张（含全部详情图引用 + 主图素材 + 未使用素材）。
    assets = comp.state.gallery_assets(KEY)
    assert len(assets) >= 12
    used = set()
    for style in view.styles:
        for variant in style.variants:
            used.update(item.sha256 for item in variant.detail_media)
    gallery_shas = {asset.sha256 for asset in assets}
    assert used.issubset(gallery_shas)

    # 至少一个 READY Hero 版本，绑定覆盖全部活动 Variant，名称符合 V2 10.3。
    heroes = comp.state.hero_versions(KEY)
    ready = [h for h in heroes if h.status.value == "ready"]
    assert len(ready) >= 1
    assert ready[0].hero_version_id == fixture.SEED_READY_VERSION_ID
    bound = {binding.variant_id for binding in ready[0].bindings}
    assert bound == set(ACTIVE_VARIANTS)
    for binding in ready[0].bindings:
        assert binding.sha256 in gallery_shas
    # 真实浏览器验收覆盖两种颜色共享 M 尺码、同色 S/M 多尺码，以及最新 READY
    # 版本只绑定部分变体的识别场景。
    dimensions = {
        variant_id: dict(variant_of(view, variant_id).dimensions)
        for variant_id in ACTIVE_VARIANTS
    }
    assert dimensions["v-1001"] == {"color": "negro", "size": "s"}
    assert dimensions["v-1002"] == {"color": "negro", "size": "m"}
    assert dimensions["v-1003"] == {"color": "azul", "size": "m"}
    partial = [h for h in ready if h.hero_version_id == "hero-ready-partial"][0]
    assert {binding.variant_id for binding in partial.bindings} == {"v-1001", "v-1002"}
    assert "v-1003" not in {binding.variant_id for binding in partial.bindings}
    # 缺绑定必须保持缺失事实，浏览器层不应把旧 READY 的 v-1003 图片冒充为最新版本绑定。
    assert any(binding.variant_id == "v-1003" for binding in ready[0].bindings)
    # 可创建 DRAFT：Hero 写服务 create_draft 动作可用（其余动作测试见后文）。
    result = comp.hero_mutation.execute(hero_command(
        HeroMutationAction.CREATE_DRAFT,
        version_id="hero-draft-seed-check", key="seed-check-create",
        version_name="Boceto-Verificacion"))
    assert result.status.value == "applied"
    names = {h.version_name for h in comp.state.hero_versions(KEY)}
    assert "Boceto-Verificacion" in names


def test_fixture_images_decodable_and_facts_match() -> None:
    comp = new_composition()
    for asset in comp.state.gallery_assets(KEY):
        content = comp.state.blob_bytes(asset.sha256)
        assert content is not None and content
        width, height = fixture.decode_synthetic_png(content)
        assert (width, height) == (asset.width, asset.height)
        assert asset.image_format == "png"
        # probe（真实上传路径用同一解码器）返回同一稳定事实。
        facts = fixture.probe_image_bytes(content)
        assert facts.image_format == "png"
        assert (facts.width, facts.height) == (asset.width, asset.height)


def test_fixture_probe_rejects_undecodable_and_viewer_readonly() -> None:
    comp = new_composition()
    with pytest.raises(PermissionDeniedError):
        comp.detail.execute(detail_command(
            DetailMediaAction.MOVE, source=current_source(comp),
            key="viewer-write", actor="alice",
            variant_id="v-1001", from_index=0, to_index=1))
    with pytest.raises(ValidationFailedError):
        fixture.probe_image_bytes(b"not-an-image")


# ========================================================== 详情图动作持久化


def test_detail_move_persists_order_and_advances_revision() -> None:
    comp = new_composition()
    before = detail_shas_of(workspace_view(comp), "v-1001")
    # remove-then-insert：from 0 → to 2 即在移出后的列表下标 2 插入（等价追加）。
    moved = [before[1], before[2], before[0]]
    source = current_source(comp)
    result = comp.detail.execute(detail_command(
        DetailMediaAction.MOVE, source=source, key="mv-a",
        variant_id="v-1001", from_index=0, to_index=2))
    assert result.status is DetailMediaApplyStatus.APPLIED
    assert result.revision_id == f"detail-revision-mv-a"
    assert result.source_revision_id == source[0]
    assert result.source_revision_number == source[1]
    assert result.mutation_id == "detail-mutation-mv-a"
    assert result.replayed is False
    # 刷新可观察：顺序已持久化、Revision 前移且编号 +1。
    after = workspace_view(comp)
    assert detail_shas_of(after, "v-1001") == moved
    assert after.revision_id == f"detail-revision-mv-a"
    assert after.revision_number == source[1] + 1


def test_detail_replace_at_persists_single_slot() -> None:
    comp = new_composition()
    view = workspace_view(comp)
    old = detail_shas_of(view, "v-1001")
    replacement = comp.state.gallery_assets(KEY)[-1].sha256
    result = comp.detail.execute(detail_command(
        DetailMediaAction.REPLACE_AT, source=current_source(comp), key="rp-a",
        variant_id="v-1001", index=1, media_ref=MediaRef(sha256=replacement)))
    assert result.status is DetailMediaApplyStatus.APPLIED
    new_shas = detail_shas_of(workspace_view(comp), "v-1001")
    assert new_shas[1] == replacement
    assert new_shas[0] == old[0] and new_shas[2] == old[2]
    with pytest.raises(InvalidArgumentError):
        comp.detail.execute(detail_command(
            DetailMediaAction.REPLACE_AT, source=current_source(comp),
            key="rp-out", variant_id="v-1001", index=99,
            media_ref=MediaRef(sha256=replacement)))


def test_detail_set_ordered_full_set_and_clear() -> None:
    comp = new_composition()
    assets = comp.state.gallery_assets(KEY)
    ordered = [assets[-2].sha256, assets[-1].sha256, assets[-3].sha256]
    result = comp.detail.execute(detail_command(
        DetailMediaAction.SET_ORDERED, source=current_source(comp), key="so-a",
        variant_id="v-1002",
        media_refs=tuple(MediaRef(sha256=sha) for sha in ordered)))
    assert result.status is DetailMediaApplyStatus.APPLIED
    assert detail_shas_of(workspace_view(comp), "v-1002") == ordered
    # 显式清空（空数组）→ 列表为空且 Revision 前移。
    result = comp.detail.execute(detail_command(
        DetailMediaAction.SET_ORDERED, source=current_source(comp), key="so-b",
        variant_id="v-1002", media_refs=()))
    assert result.status is DetailMediaApplyStatus.APPLIED
    assert detail_shas_of(workspace_view(comp), "v-1002") == []
    # 内容无变化 → NO_CHANGE（不推进 Revision / 不生成新身份）。
    before_rev = workspace_view(comp)
    result = comp.detail.execute(detail_command(
        DetailMediaAction.SET_ORDERED, source=current_source(comp), key="so-c",
        variant_id="v-1002", media_refs=()))
    assert result.status is DetailMediaApplyStatus.NO_CHANGE
    after_rev = workspace_view(comp)
    assert (after_rev.revision_id, after_rev.revision_number) == (
        before_rev.revision_id, before_rev.revision_number)


def test_detail_apply_source_to_all_copies_to_all_active_variants() -> None:
    comp = new_composition()
    source = "v-1003"
    # 先给 source 一个与其它变体不同的顺序，再 apply to all。
    shas = detail_shas_of(workspace_view(comp), source)
    reordered = [shas[1], shas[2], shas[0]]
    comp.detail.execute(detail_command(
        DetailMediaAction.SET_ORDERED, source=current_source(comp), key="aa0",
        variant_id=source,
        media_refs=tuple(MediaRef(sha256=sha) for sha in reordered)))
    result = comp.detail.execute(detail_command(
        DetailMediaAction.APPLY_SOURCE_TO_ALL, source=current_source(comp),
        key="aa1", source_variant_id=source))
    assert result.status is DetailMediaApplyStatus.APPLIED
    view = workspace_view(comp)
    for variant_id in ACTIVE_VARIANTS:
        assert detail_shas_of(view, variant_id) == reordered
    # 再次 apply（全部相同）→ NO_CHANGE（无新 Revision）。
    source2 = current_source(comp)
    result = comp.detail.execute(detail_command(
        DetailMediaAction.APPLY_SOURCE_TO_ALL, source=source2, key="aa2",
        source_variant_id=source))
    assert result.status is DetailMediaApplyStatus.NO_CHANGE
    # 未知 source variant → 稳定 not_found。
    with pytest.raises(NotFoundError):
        comp.detail.execute(detail_command(
            DetailMediaAction.APPLY_SOURCE_TO_ALL, source=current_source(comp),
            key="aa-x", source_variant_id="v-9999"))


def test_detail_stale_source_revision_returns_stable_conflict() -> None:
    comp = new_composition()
    stale = current_source(comp)
    comp.detail.execute(detail_command(
        DetailMediaAction.MOVE, source=stale, key="stale-1",
        variant_id="v-1001", from_index=0, to_index=1))
    with pytest.raises(ConflictError) as exc:
        comp.detail.execute(detail_command(
            DetailMediaAction.MOVE, source=stale, key="stale-2",
            variant_id="v-1001", from_index=0, to_index=2))
    assert exc.value.code.value == "conflict"
    assert exc.value.details["reason"] == "version_mismatch"


# ============================================================ 幂等与失败注入


def test_detail_idempotency_replay_and_payload_conflict() -> None:
    comp = new_composition()
    source = current_source(comp)
    first = comp.detail.execute(detail_command(
        DetailMediaAction.MOVE, source=source, key="idem-1",
        variant_id="v-1001", from_index=0, to_index=2))
    assert first.status is DetailMediaApplyStatus.APPLIED
    # 同键 + 同载荷（原始 source 身份）→ 同结果（replayed=True，幂等重放）。
    replay = comp.detail.execute(detail_command(
        DetailMediaAction.MOVE, source=source, key="idem-1",
        variant_id="v-1001", from_index=0, to_index=2))
    assert replay.status is DetailMediaApplyStatus.APPLIED
    assert replay.replayed is True
    assert (replay.revision_id, replay.mutation_id) == (
        first.revision_id, first.mutation_id)
    # 同键 + 不同载荷 → 稳定幂等冲突（拒绝；零写入）。
    with pytest.raises(IdempotencyConflictError) as exc:
        comp.detail.execute(detail_command(
            DetailMediaAction.MOVE, source=source, key="idem-1",
            variant_id="v-1001", from_index=1, to_index=2))
    assert exc.value.code.value == "idempotency_conflict"
    # 状态保持第一次结果（未被后续请求改写）。
    view = workspace_view(comp)
    assert view.revision_id == first.revision_id


def test_fail_next_detail_single_shot_and_state_unchanged() -> None:
    comp = new_composition()
    state = comp.state
    before = workspace_view(comp)
    state.fail_next_detail = True
    # 下一次详情写（新幂等键、合法当前 source）→ 稳定冲突（fixture_fail_next）。
    with pytest.raises(ConflictError) as exc:
        comp.detail.execute(detail_command(
            DetailMediaAction.MOVE, source=current_source(comp), key="fn-1",
            variant_id="v-1001", from_index=0, to_index=1))
    assert exc.value.details["reason"] == "fixture_fail_next"
    # 单次：自动解除武装，状态零变化。
    assert state.fail_next_detail is False
    after = workspace_view(comp)
    assert after.revision_id == before.revision_id
    assert after.revision_number == before.revision_number
    assert detail_shas_of(after, "v-1001") == detail_shas_of(before, "v-1001")
    # 后续写恢复正常。
    result = comp.detail.execute(detail_command(
        DetailMediaAction.MOVE, source=current_source(comp), key="fn-2",
        variant_id="v-1001", from_index=0, to_index=1))
    assert result.status is DetailMediaApplyStatus.APPLIED


def test_fail_next_control_endpoint_never_enters_production_create_app() -> None:
    # 正式 create_app（不注入任何 fixture 服务）不包含 fixture 控制端点。
    app = create_app(
        resolve_user_role=fixture.FixedUserAccessResolver(dict(fixture.DEMO_USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
        media_services=None,
    )
    paths = [str(getattr(route, "path", "")) for route in app.routes]
    assert not any("fixture" in path for path in paths)


# =========================================================== Hero 版本八动作


def test_hero_create_bind_promote_query_lifecycle() -> None:
    comp = new_composition()
    service = comp.hero_mutation
    # create draft
    result = service.execute(hero_command(
        HeroMutationAction.CREATE_DRAFT, version_id="hero-lc-1",
        key="lc-create", version_name="Boceto-Ciclo"))
    assert result.status.value == "applied"
    assert result.hero_version_id == "hero-lc-1"
    # 绑定三个活动 Variant（复用 seed READY 版本的主图素材 sha）。
    ready = [h for h in comp.state.hero_versions(KEY)
             if h.status.value == "ready"][0]
    covers = {binding.variant_id: binding.sha256 for binding in ready.bindings}
    for variant_id in ACTIVE_VARIANTS:
        result = service.execute(hero_command(
            HeroMutationAction.SET_BINDING, version_id="hero-lc-1",
            key=f"lc-bind-{variant_id}",
            binding=HeroVersionBinding(variant_id=variant_id,
                                       sha256=covers[variant_id])))
        assert result.status.value == "applied"
    # 未绑满时 promote → InvalidStateError（缺绑定，域规则）。
    comp2_extra = new_composition()  # 独立组合：只绑 1 个变体再 promote
    service2 = comp2_extra.hero_mutation
    ready2 = [h for h in comp2_extra.state.hero_versions(KEY)
              if h.status.value == "ready"][0]
    cover2 = {b.variant_id: b.sha256 for b in ready2.bindings}
    service2.execute(hero_command(
        HeroMutationAction.CREATE_DRAFT, version_id="hero-partial",
        key="p-create", version_name="Boceto-Parcial"))
    service2.execute(hero_command(
        HeroMutationAction.SET_BINDING, version_id="hero-partial",
        key="p-bind",
        binding=HeroVersionBinding(variant_id=ACTIVE_VARIANTS[0],
                                   sha256=cover2[ACTIVE_VARIANTS[0]])))
    with pytest.raises(InvalidStateError):
        service2.execute(hero_command(
            HeroMutationAction.PROMOTE, version_id="hero-partial",
            key="p-promote"))
    # 绑满后 promote → READY，并出现在只读列表。
    result = service.execute(hero_command(
        HeroMutationAction.PROMOTE, version_id="hero-lc-1", key="lc-promote"))
    assert result.status.value == "applied"
    heroes = comp.state.hero_versions(KEY)
    promoted = [h for h in heroes if h.hero_version_id == "hero-lc-1"][0]
    assert promoted.status.value == "ready"
    listing = comp.hero_query.list(KEY, alice_ctx())
    assert any(v.hero_version_id == "hero-lc-1" and v.status.value == "ready"
               for v in listing)
    detail = comp.hero_query.get(KEY, "hero-lc-1", alice_ctx())
    assert detail.version_name == "Boceto-Ciclo"
    # READY 后不可原地改名 → InvalidStateError。
    with pytest.raises(InvalidStateError):
        service.execute(hero_command(
            HeroMutationAction.RENAME_DRAFT, version_id="hero-lc-1",
            key="lc-rename", version_name="NoPermitido"))


def test_hero_rename_delete_archive_clone_flow() -> None:
    comp = new_composition()
    service = comp.hero_mutation
    # rename draft
    service.execute(hero_command(
        HeroMutationAction.CREATE_DRAFT, version_id="hero-flow-1",
        key="f-create", version_name="Boceto-A"))
    result = service.execute(hero_command(
        HeroMutationAction.RENAME_DRAFT, version_id="hero-flow-1",
        key="f-rename", version_name="Boceto-B"))
    assert result.status.value == "applied"
    assert [h for h in comp.state.hero_versions(KEY)
            if h.hero_version_id == "hero-flow-1"][0].version_name == "Boceto-B"
    # 同 Product 名称（不区分大小写）已被占用 → 稳定 ConflictError。
    with pytest.raises(ConflictError):
        service.execute(hero_command(
            HeroMutationAction.CREATE_DRAFT, version_id="hero-flow-dup",
            key="f-dup", version_name="boceto-b"))
    # delete draft（DELETE_DRAFT 只删 DRAFT）。
    result = service.execute(hero_command(
        HeroMutationAction.DELETE_DRAFT, version_id="hero-flow-1",
        key="f-delete"))
    assert result.status.value == "applied"
    assert not [h for h in comp.state.hero_versions(KEY)
                if h.hero_version_id == "hero-flow-1"]
    # clone seed READY → 新 DRAFT（复用绑定；可改名），archive READY。
    ready = [h for h in comp.state.hero_versions(KEY)
             if h.status.value == "ready"][0]
    result = service.execute(hero_command(
        HeroMutationAction.CLONE_DRAFT, version_id="hero-clone-1",
        key="f-clone", source_version_id=ready.hero_version_id,
        version_name="Venta-Invierno-2026-2"))
    assert result.status.value == "applied"
    cloned = [h for h in comp.state.hero_versions(KEY)
              if h.hero_version_id == "hero-clone-1"][0]
    assert cloned.status.value == "draft"
    assert len(cloned.bindings) == 3
    # remove_binding：移除一个 Variant 绑定（DRAFT 可编辑；移除后计数减少）。
    result = service.execute(hero_command(
        HeroMutationAction.REMOVE_BINDING, version_id="hero-clone-1",
        key="f-unbind", variant_id=ACTIVE_VARIANTS[0]))
    assert result.status.value == "applied"
    after_unbind = [h for h in comp.state.hero_versions(KEY)
                    if h.hero_version_id == "hero-clone-1"][0]
    assert len(after_unbind.bindings) == 2
    assert all(b.variant_id != ACTIVE_VARIANTS[0]
               for b in after_unbind.bindings)
    result = service.execute(hero_command(
        HeroMutationAction.ARCHIVE, version_id=ready.hero_version_id,
        key="f-archive"))
    assert result.status.value == "applied"
    archived = [h for h in comp.state.hero_versions(KEY)
                if h.hero_version_id == ready.hero_version_id][0]
    assert archived.status.value == "archived"
    # DRAFT 克隆 → 拒绝（域规则：DRAFT 直接编辑即可）。
    with pytest.raises(InvalidStateError):
        service.execute(hero_command(
            HeroMutationAction.CLONE_DRAFT, version_id="hero-clone-x",
            key="f-clone-x", source_version_id="hero-clone-1",
            version_name="Clon-De-Draft"))


def test_hero_idempotency_replay_and_payload_conflict() -> None:
    comp = new_composition()
    service = comp.hero_mutation
    command = hero_command(
        HeroMutationAction.CREATE_DRAFT, version_id="hero-idem-1",
        key="hi-1", version_name="Boceto-Idempotente")
    first = service.execute(command)
    assert first.replayed is False
    replay = service.execute(command)
    assert replay.replayed is True
    assert replay.hero_version_id == first.hero_version_id
    # 同键不同载荷 → 稳定幂等冲突。
    with pytest.raises(IdempotencyConflictError):
        service.execute(hero_command(
            HeroMutationAction.CREATE_DRAFT, version_id="hero-idem-x",
            key="hi-1", version_name="Otro-Nombre"))
    # 名称唯一性仍保持（原 DRAFT 未受影响）。
    assert [h for h in comp.state.hero_versions(KEY)
            if h.hero_version_id == "hero-idem-1"][0].version_name == \
        "Boceto-Idempotente"


# ========================================================= Gallery 上传/读取


def test_gallery_upload_replace_chain_persists() -> None:
    comp = new_composition()
    content = new_png_bytes(rgb=(12, 140, 90))
    import hashlib
    expected_sha = hashlib.sha256(content).hexdigest()
    command = GalleryUploadCommand(
        context=bob_ctx("up-chain-1"),
        mutation_id="gal-up-chain-1",
        product_key=KEY,
        basename="detalle-nuevo.png",
        content=content,
    )
    result = comp.gallery_upload.upload(command)
    assert result.sha256 == expected_sha
    assert result.image_format == "png"
    assert result.replayed is False
    # 列表出现新素材；read 返回同一 bytes（内容寻址）。
    listing = comp.gallery_query.list(KEY, alice_ctx())
    assert any(asset.sha256 == expected_sha for asset in listing)
    media = comp.gallery_query.read(KEY, expected_sha, alice_ctx())
    assert media.content == content
    assert media.image_format == "png"
    # 同键同载荷上传重放 → replayed=True 同结果；同键不同文件 → 幂等冲突。
    replay = comp.gallery_upload.upload(GalleryUploadCommand(
        context=bob_ctx("up-chain-1"),
        mutation_id="gal-up-chain-1",
        product_key=KEY,
        basename="detalle-nuevo.png",
        content=content,
    ))
    assert replay.replayed is True and replay.sha256 == expected_sha
    with pytest.raises(IdempotencyConflictError):
        comp.gallery_upload.upload(GalleryUploadCommand(
            context=bob_ctx("up-chain-1"),
            mutation_id="gal-up-chain-1",
            product_key=KEY,
            basename="otro-nombre.png",
            content=content,
        ))
    # 替换上传链路：把新素材 replace_at 到 v-1001 的 0 号槽 → 刷新后可见。
    result = comp.detail.execute(detail_command(
        DetailMediaAction.REPLACE_AT, source=current_source(comp),
        key="up-replace", variant_id="v-1001", index=0,
        media_ref=MediaRef(sha256=expected_sha)))
    assert result.status is DetailMediaApplyStatus.APPLIED
    shas = detail_shas_of(workspace_view(comp), "v-1001")
    assert shas[0] == expected_sha
    # Viewer 只读可读取；viewer 上传被 403 拒绝（product.write 缺失）。
    with pytest.raises(PermissionDeniedError):
        comp.gallery_upload.upload(GalleryUploadCommand(
            context=alice_ctx("up-alice"),
            mutation_id="gal-up-alice",
            product_key=KEY,
            basename="no-permitido.png",
            content=content,
        ))


# ========================================================= loopback / demo 身份


def test_validate_loopback_host_only_allows_loopback() -> None:
    for host in ("127.0.0.1", "::1", " 127.0.0.1 ", " ::1 "):
        assert fixture.validate_loopback_host(host) == host.strip()
    for host in ("0.0.0.0", "localhost", "example.com", "127.0.0.2", "",
                 None, 8878, "::ffff:127.0.0.1"):
        with pytest.raises(ValueError):
            fixture.validate_loopback_host(host)  # type: ignore[arg-type]


async def _invoke_wrapper_scope(peer_host: str,
                                method: str) -> list[tuple[str, str]]:
    """把合成 demo 身份包装应用于单个 ASGI scope（无网络；进程内）。"""
    captured: list[tuple[str, str]] = []

    async def inner(scope: dict[str, Any], receive: Any, send: Any) -> None:
        captured.extend(
            (key.decode("latin-1").lower(), value.decode("latin-1"))
            for key, value in scope.get("headers", [])
        )
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def dummy_send(message: dict[str, Any]) -> None:
        return None

    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "path": "/products/calzas-rojas/media/gallery",
        "client": (peer_host, 54321),
        "headers": [],
    }
    wrapper_app = fixture.demo_identity_app(inner, actor="bob")
    await wrapper_app(scope, receive, dummy_send)
    return captured


def test_demo_identity_injected_only_for_loopback_peers() -> None:
    # 回环 peer + 缺身份头 → 注入演示 actor bob。
    headers = asyncio.run(_invoke_wrapper_scope("127.0.0.1", "GET"))
    assert dict(headers).get("x-authenticated-user") == "bob"
    headers = asyncio.run(_invoke_wrapper_scope("::1", "GET"))
    assert dict(headers).get("x-authenticated-user") == "bob"
    # 非回环 peer → 不做任何注入（原样交给安全门禁 fail-closed）。
    headers = asyncio.run(_invoke_wrapper_scope("203.0.113.7", "POST"))
    assert all(key != "x-authenticated-user" for key, _ in headers)
    assert "x-authenticated-user" not in dict(headers)


def test_fixture_parse_args_rejects_non_loopback_host() -> None:
    with pytest.raises(SystemExit):
        fixture.parse_args(["--host", "0.0.0.0"])
    namespace = fixture.parse_args(["--host", "::1", "--port", "8879"])
    assert namespace.host == "::1"
    assert namespace.port == 8879
    with pytest.raises(ValueError):
        fixture.run_fixture_server(host="0.0.0.0", port=8878)


# ======================================= Web 整链路（TestClient；进程内无网络）


def _csrf(app: Any, actor: str, host: str = "testserver") -> str:
    token = app.state.csrf.issue(actor=actor, host=host)
    assert token is not None
    return token


def _write_headers(app: Any, actor: str, key: str,
                   host: str = "testserver",
                   origin: str = "http://testserver") -> dict[str, str]:
    return {
        X_AUTHENTICATED_USER: actor,
        "X-CSRF-Token": _csrf(app, actor, host),
        "Idempotency-Key": key,
        "Origin": origin,
    }


def test_fixture_app_browser_flow_pages_and_writes() -> None:
    comp = new_composition()
    app = fixture.build_fixture_app(comp)
    with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"},
                    raise_server_exceptions=False) as client:
        # 媒体页面壳可达（含 csrf meta，供浏览器写请求）。
        page = client.get(f"/products/{KEY}/media/gallery")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert 'data-product-key="calzas-rojas"' in page.text
        # 工作区/素材/主图只读数据可达。
        ws = client.get(f"/api/v1/products/{KEY}/media-workspace").json()["data"]
        gallery = client.get(f"/api/v1/products/{KEY}/gallery").json()["data"]
        heroes = client.get(f"/api/v1/products/{KEY}/hero-versions").json()["data"]
        assert len(gallery) >= 12
        assert any(h["status"] == "ready" for h in heroes)
        # move 写请求（真实 router + 门禁）：成功并持久化。
        source = {"source_revision_id": ws["revision_id"],
                  "source_revision_number": ws["revision_number"]}
        variant = ws["styles"][0]["variants"][0]
        payload = {**source, "action": "move", "variant_id": variant["variant_id"],
                   "from_index": 0, "to_index": 2}
        resp = client.post(f"/api/v1/products/{KEY}/detail-media/actions",
                           json=payload,
                           headers=_write_headers(app, "bob", "http-move-1"))
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["status"] == "applied"
        assert data["replayed"] is False
        # 同请求重试（同 Idempotency-Key + 同 body）→ 幂等重放。
        resp = client.post(f"/api/v1/products/{KEY}/detail-media/actions",
                           json=payload,
                           headers=_write_headers(app, "bob", "http-move-1"))
        assert resp.status_code == 200
        assert resp.json()["data"]["replayed"] is True
        assert resp.json()["data"]["revision_id"] == data["revision_id"]
        # 刷新后工作区 Revision 与顺序持久化。
        ws2 = client.get(f"/api/v1/products/{KEY}/media-workspace").json()["data"]
        assert ws2["revision_id"] == data["revision_id"]
        assert ws2["revision_number"] == ws["revision_number"] + 1
        new_shas = [item["sha256"]
                    for item in ws2["styles"][0]["variants"][0]["detail_media"]]
        original = [item["sha256"]
                    for item in variant["detail_media"]]
        assert new_shas == [original[1], original[2], original[0]]


def test_fixture_app_control_endpoint_and_fail_next_rollback() -> None:
    comp = new_composition()
    app = fixture.build_fixture_app(comp)
    with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"},
                    raise_server_exceptions=False) as client:
        ws = client.get(f"/api/v1/products/{KEY}/media-workspace").json()["data"]
        variant = ws["styles"][0]["variants"][0]
        base_payload = {
            "source_revision_id": ws["revision_id"],
            "source_revision_number": ws["revision_number"],
            "action": "move",
            "variant_id": variant["variant_id"],
            "from_index": 0, "to_index": 1,
        }
        # 控制端点受身份/CSRF 门禁保护：匿名 → 401。
        with TestClient(app, raise_server_exceptions=False) as anonymous:
            resp = anonymous.post("/api/v1/fixture/fail-next-detail", json={})
            assert resp.status_code == 401
        # 武装下一次详情写失败。
        resp = client.post("/api/v1/fixture/fail-next-detail", json={},
                           headers=_write_headers(app, "bob", "http-arm-1"))
        assert resp.status_code == 200
        assert resp.json()["data"] == {"armed": True, "scope": "detail-write"}
        resp = client.post(f"/api/v1/products/{KEY}/detail-media/actions",
                           json=base_payload,
                           headers=_write_headers(app, "bob", "http-move-armed"))
        assert resp.status_code == 409
        body = resp.json()["error"]
        assert body["code"] == "conflict"
        assert body["details"]["reason"] == "fixture_fail_next"
        # 失败零状态变化；下一次（新键）写成功。
        ws2 = client.get(f"/api/v1/products/{KEY}/media-workspace").json()["data"]
        assert ws2["revision_id"] == ws["revision_id"]
        assert ws2["revision_number"] == ws["revision_number"]
        fresh = {
            "source_revision_id": ws["revision_id"],
            "source_revision_number": ws["revision_number"],
            "action": "move",
            "variant_id": variant["variant_id"],
            "from_index": 0, "to_index": 1,
        }
        resp = client.post(f"/api/v1/products/{KEY}/detail-media/actions",
                           json=fresh,
                           headers=_write_headers(app, "bob", "http-move-ok"))
        assert resp.status_code == 200
        assert resp.json()["data"]["status"] == "applied"


def test_fixture_app_port_host_and_origin_same_origin_writes() -> None:
    """allowed_hosts 同时含裸 hostname 与 host:port：带端口的真实浏览器同源写可过。"""
    comp = new_composition()
    app = fixture.build_fixture_app(comp)
    base_url = "http://127.0.0.1:8878"
    headers = {X_AUTHENTICATED_USER: "bob"}
    with TestClient(app, base_url=base_url, headers=headers,
                    raise_server_exceptions=False) as client:
        ws = client.get(f"/api/v1/products/{KEY}/media-workspace")
        assert ws.status_code == 200
        data = ws.json()["data"]
        variant = data["styles"][0]["variants"][0]
        payload = {
            "source_revision_id": data["revision_id"],
            "source_revision_number": data["revision_number"],
            "action": "move",
            "variant_id": variant["variant_id"],
            "from_index": 0, "to_index": 2,
        }
        write_headers = _write_headers(app, "bob", "port-write-1",
                                       host="127.0.0.1:8878",
                                       origin=base_url)
        resp = client.post(f"/api/v1/products/{KEY}/detail-media/actions",
                           json=payload, headers=write_headers)
        assert resp.status_code == 200
        assert resp.json()["data"]["status"] == "applied"
    # 非回环 Origin hostname 不放松生产门禁：外部 host → Origin 拒绝。
    app_closed = fixture.build_fixture_app(comp)
    with TestClient(app_closed, headers={X_AUTHENTICATED_USER: "bob"},
                    raise_server_exceptions=False) as client:
        ws = client.get(f"/api/v1/products/{KEY}/media-workspace").json()["data"]
        variant = ws["styles"][0]["variants"][0]
        payload = {
            "source_revision_id": ws["revision_id"],
            "source_revision_number": ws["revision_number"],
            "action": "move",
            "variant_id": variant["variant_id"],
            "from_index": 0, "to_index": 2,
        }
        resp = client.post(f"/api/v1/products/{KEY}/detail-media/actions",
                           json=payload,
                           headers=_write_headers(app, "bob", "evil-origin-1",
                                                  origin="http://evil.example"))
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "forbidden"
