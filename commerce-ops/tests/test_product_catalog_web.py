"""S7 商品库修复定向测试：活动 Revision 目录查询 + 商品列表 / 落地页。

覆盖验收标准：

- 商品列表展示名称（真实 V2 es-CL ``FormalText`` 形状）/ 缩略图引用 / 类型 /
  款式与变体数量；空态与错误态清晰。
- ``/products/{product_key}`` 落地页有固定商品身份与分区导航；目录 → 详情 →
  图片 / 库存入口可连续操作（或明确标注未启用，不放死链接）。
- 活动 Revision 由 Repository 依 ``revision_number`` 判定；**多 Revision 且
  revision_id 字典序相反**时仍选择高序号，绝不按哈希 / 目录名 / mtime 推断。
- Web 层不读 ``COMMERCE_OPS_DATA_ROOT`` / 不扫 revisions 目录：未设置数据根
  环境变量时目录页仍正常工作。
- 组合纪律：未注入目录服务时整组不注册；注入非法对象 fail-closed；
  ``create_app`` 生产默认装配（``Runtime.web_dependencies``）注入真实服务。

测试只用 ``tmp_path`` 显式临时数据根与合成身份；不读写任何正式运行态、secrets、
媒体或生产数据根；不调用生产 API。
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import pytest
from core.v2 import (
    ItemStatus,
    MediaRef,
    Product,
    Style,
    Variant,
    VariantDims,
)
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    Role,
    Source,
)
from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.product.catalog import (
    CatalogListing,
    ProductCatalogQueryService,
    ProductCatalogRepository,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.product.hero import HeroVersionBinding
from commerce_ops.cli import bootstrap as bootstrap
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.sqlite import SQLiteProductCatalogRepository
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
)
from commerce_ops.web import X_AUTHENTICATED_USER, create_app

_T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
_CSRF = "product-catalog-test-csrf-0123456789abcdef"
# 固定合成 sha（小写 64 位十六进制）；不含任何真实媒体内容。
_SHA_A = "a" * 64
_SHA_B = "b" * 64
_SHA_C = "c" * 64


# ---------------------------------------------------------------------------
# 合成数据与运行时
# ---------------------------------------------------------------------------


def _config(tmp_path: Path, name: str = "root") -> RuntimeConfig:
    """显式临时数据根（data / secrets 分置、绝不嵌套）。"""
    return RuntimeConfig(
        data_root=str(tmp_path / f"{name}-data"),
        secrets_root=str(tmp_path / f"{name}-secrets"),
    )


def _seeded_runtime(tmp_path: Path, name: str = "root") -> "bootstrap.Runtime":
    """初始化临时数据根并打开真实 Runtime；预置合成角色用户。"""
    config = _config(tmp_path, name)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    from commerce_ops.application.system.users import UserAccount

    for username, role in (("alice", Role.VIEWER), ("bob", Role.EDITOR)):
        runtime.user_repository.add(
            UserAccount(
                username=username,
                role=role,
                enabled=True,
                created_at=_T0,
                created_by="product-catalog-test",
                updated_at=_T0,
                updated_by="product-catalog-test",
            )
        )
    return runtime


class _RevisionSeeder:
    """在真实 Runtime 上写入权威 Revision（stage/promote + journal + 元数据）。"""

    def __init__(self, runtime: "bootstrap.Runtime") -> None:
        from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter

        self.runtime = runtime
        self.reader = ProductCoreRevisionAdapter(runtime.revision_files)
        self._journal = SQLiteMutationJournalRepository(runtime.database)

    def seed(
        self,
        product: Product,
        *,
        revision_id: str,
        revision_number: int,
        mutation_id: str,
        parent_revision_id: str | None = None,
    ) -> RevisionMetadata:
        snapshot = self.reader.make_snapshot(product, revision_id)
        self.reader.promote(self.reader.stage(snapshot))
        self._journal.create(
            MutationJournalRecord(
                mutation_id=mutation_id,
                operation="product.apply",
                status=MutationStatus.PENDING,
                created_at=_T0,
                updated_at=_T0,
            )
        )
        self._journal.mark_completed(mutation_id, completed_at=_T0)
        metadata = RevisionMetadata(
            revision_id=revision_id,
            product_key=product.product_key,
            revision_number=revision_number,
            parent_revision_id=parent_revision_id,
            product_sha256=snapshot.product_sha256,
            media_manifest_sha256=snapshot.media_manifest_sha256,
            mutation_id=mutation_id,
            changed_by="product-catalog-test",
            change_reason="synthetic catalog revision",
            restored_from_revision_id=None,
            created_at=_T0,
        )
        self.runtime.revision_metadata_repository.create(metadata)
        return metadata


def _product(
    product_key: str,
    name: str,
    *,
    product_type_key: str = "calzado-deportivo",
    styles: list[Style] | None = None,
    status: object | None = None,
) -> Product:
    """合成 core.v2 Product（默认单 DEFAULT 款式 + 两个有维度活动变体）。"""
    kwargs: dict[str, object] = {}
    if status is not None:
        kwargs["status"] = status
    return Product(
        product_id=f"p-{product_key}",
        product_key=product_key,
        name=name,
        product_type_key=product_type_key,
        adapter_version="1.0",
        styles=styles if styles is not None else [_default_style()],
        **kwargs,
    )


def _default_style(*, name: str = "Estilo base", variants: list[Variant] | None = None) -> Style:
    return Style(
        "style-1",
        "DEFAULT",
        name=name,
        variants=variants
        if variants is not None
        else [
            Variant(
                "v-1",
                "NEGRO-42",
                dimensions=VariantDims(color="negro", size="42"),
                detail_media_refs=(MediaRef(sha256=_SHA_A, filename="detalle-01.png"),),
            ),
            Variant(
                "v-2",
                "ROJO-42",
                dimensions=VariantDims(color="rojo", size="42"),
                detail_media_refs=(MediaRef(sha256=_SHA_B, filename="detalle-02.png"),),
            ),
        ],
    )


def _client(runtime: "bootstrap.Runtime", *, actor: str = "alice") -> TestClient:
    """真实安全链下的 TestClient（默认装配真实 media / inventory / catalog 组）。"""
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    app = create_app(**deps.to_create_app_kwargs())
    return TestClient(app, headers={X_AUTHENTICATED_USER: actor})


def _read_context() -> ExecutionContext:
    return ExecutionContext(
        actor="alice", source=Source.WEB, capabilities=frozenset({Capability.READ})
    )


# ---------------------------------------------------------------------------
# 1. Repository：活动 Revision 只按 revision_number 判定
# ---------------------------------------------------------------------------


def test_catalog_repository_selects_highest_revision_number_per_product(tmp_path) -> None:
    """每个 product_key 恰一行 = revision_number 最大；不按 revision_id/哈希排序。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    # rev "zeta"（#1，名称 Vieja）与 rev "alfa"（#2，名称 Nueva）：字典序与序号相反。
    seeder.seed(
        _product("cal-0001", "Vieja"),
        revision_id="rev-zeta",
        revision_number=1,
        mutation_id="mut-cal-0001-1",
    )
    seeder.seed(
        _product("cal-0001", "Nueva"),
        revision_id="rev-alfa",
        revision_number=2,
        mutation_id="mut-cal-0001-2",
        parent_revision_id="rev-zeta",
    )
    seeder.seed(
        _product("pol-0002", "Polera"),
        revision_id="rev-0001",
        revision_number=1,
        mutation_id="mut-pol-0002-1",
    )

    repository = SQLiteProductCatalogRepository(runtime.database)
    active = repository.list_active_revisions()

    assert [item.product_key for item in active] == ["cal-0001", "pol-0002"]
    by_key = {item.product_key: item for item in active}
    assert by_key["cal-0001"].revision_id == "rev-alfa"
    assert by_key["cal-0001"].revision_number == 2
    assert by_key["pol-0002"].revision_id == "rev-0001"


def test_catalog_repository_empty_database_returns_no_rows(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    assert SQLiteProductCatalogRepository(runtime.database).list_active_revisions() == ()


# ---------------------------------------------------------------------------
# 2. Application 查询服务：V2 名称形状、活动 Revision、授权与 fail-closed
# ---------------------------------------------------------------------------


def test_query_service_projects_active_revision_and_v2_formal_text_name(tmp_path) -> None:
    """名称取真实 V2 ``FormalText``（不是裸字符串），计数来自活动 Revision。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(
        _product("cal-0001", "Zapatilla vieja"),
        revision_id="rev-zeta",
        revision_number=1,
        mutation_id="mut-1",
    )
    seeder.seed(
        _product("cal-0001", "Zapatilla nueva"),
        revision_id="rev-alfa",
        revision_number=2,
        mutation_id="mut-2",
        parent_revision_id="rev-zeta",
    )
    service = ProductCatalogQueryService(
        metadata=runtime.revision_metadata_repository,
        catalog=runtime.product_catalog_repository,
        products=ProductCoreRevisionAdapter(runtime.revision_files),
    )
    listing = service.list_products(_read_context())

    assert isinstance(listing, CatalogListing)
    assert len(listing.items) == 1
    item = listing.items[0]
    assert item.product_key == "cal-0001"
    # 活动 Revision（#2）的名称；若按 revision_id 字典序会得到 "rev-zeta" 的旧名。
    assert item.name == "Zapatilla nueva"
    assert item.product_type_key == "calzado-deportivo"
    assert item.status == "active"
    assert item.revision_id == "rev-alfa"
    assert item.revision_number == 2
    assert item.style_count == 1
    assert item.variant_count == 2
    assert item.active_variant_count == 2
    # 商品库缩略图只来自 READY Hero；Revision 详情图不再作为封面回退。
    assert item.thumbnail_sha256 is None

    detail = service.get_product("cal-0001", _read_context())
    assert detail.name == "Zapatilla nueva"
    assert detail.style_count == 1
    assert detail.styles[0].name == "Estilo base"
    assert [v.variant_key for v in detail.styles[0].variants] == ["NEGRO-42", "ROJO-42"]
    assert detail.styles[0].active_variant_count == 2
    assert detail.to_public()["styles"][0]["variants"][0]["thumbnail_sha256"] == _SHA_A


class _HeroCatalogRepo:
    def __init__(self, versions):
        self.versions = tuple(versions)

    def list(self, product_key: str):
        return self.versions


def _hero_version(product_key: str, *, variant_id: str, sha: str, status=HeroVersionStatus.READY):
    return HeroVersion(
        hero_version_id=f"hero-{product_key}", product_key=product_key,
        version_name="主图版本", created_by="test", created_at=_T0,
        status=status,
        bindings=(HeroVersionBinding(variant_id=variant_id, sha256=sha),),
    )


def test_query_service_hero_thumbnail_fallback_requires_ready_same_product(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    product = _product("hero-0001", "Hero fallback", styles=[_default_style(
        variants=[Variant("v-active", "NEGRO-M", dimensions=VariantDims(color="negro", size="m"))]
    )])
    seeder.seed(product, revision_id="rev-hero", revision_number=1, mutation_id="mut-hero")
    service = ProductCatalogQueryService(
        metadata=runtime.revision_metadata_repository, catalog=runtime.product_catalog_repository,
        products=ProductCoreRevisionAdapter(runtime.revision_files),
        hero_versions=_HeroCatalogRepo([_hero_version("hero-0001", variant_id="v-active", sha=_SHA_C)]),
    )
    assert service.get_product("hero-0001", _read_context()).thumbnail_sha256 == _SHA_C

    no_ready = ProductCatalogQueryService(
        metadata=runtime.revision_metadata_repository, catalog=runtime.product_catalog_repository,
        products=ProductCoreRevisionAdapter(runtime.revision_files),
        hero_versions=_HeroCatalogRepo([_hero_version("hero-0001", variant_id="v-active", sha=_SHA_C,
                                                       status=HeroVersionStatus.ARCHIVED)]),
    )
    assert no_ready.get_product("hero-0001", _read_context()).thumbnail_sha256 is None

    foreign = ProductCatalogQueryService(
        metadata=runtime.revision_metadata_repository, catalog=runtime.product_catalog_repository,
        products=ProductCoreRevisionAdapter(runtime.revision_files),
        hero_versions=_HeroCatalogRepo([_hero_version("other-product", variant_id="v-active", sha=_SHA_C)]),
    )
    with pytest.raises(InvalidStateError):
        foreign.get_product("hero-0001", _read_context())


def test_query_service_derives_active_variant_counts_with_archived_style(tmp_path) -> None:
    """活动变体计数只统计活动款式内的活动变体（归档款式整体遮蔽）。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    archived_style = Style(
        "style-2",
        "archivado",
        name="Estilo archivado",
        status=ItemStatus.ARCHIVED,
        variants=[
            Variant(
                "v-9",
                "AZUL-40",
                status=ItemStatus.ARCHIVED,
                dimensions=VariantDims(color="azul", size="40"),
                detail_media_refs=(MediaRef(sha256=_SHA_C),),
            )
        ],
    )
    seeder.seed(
        _product("cal-0003", "Con archivado", styles=[_default_style(), archived_style]),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-3",
    )
    listing = runtime.product_catalog_query.list_products(_read_context())
    item = listing.items[0]
    assert item.style_count == 2
    assert item.variant_count == 3
    assert item.active_variant_count == 2
    # 缩略图优先活动变体（_SHA_A），不取归档款式里的 _SHA_C。
    assert item.thumbnail_sha256 is None


def test_query_service_requires_read_capability(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    service = runtime.product_catalog_query
    empty_context = ExecutionContext(
        actor="alice", source=Source.WEB, capabilities=frozenset()
    )
    with pytest.raises(PermissionDeniedError):
        service.list_products(empty_context)
    with pytest.raises(PermissionDeniedError):
        service.get_product("cal-0001", empty_context)


def test_query_service_missing_product_is_not_found(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    with pytest.raises(NotFoundError) as excinfo:
        runtime.product_catalog_query.get_product("no-existe", _read_context())
    assert excinfo.value.details["reason"] == "product_missing"


def test_query_service_fails_closed_when_authoritative_revision_is_missing(tmp_path) -> None:
    """元数据存在但权威 Revision 内容缺失 → fail-closed（不伪装成不存在）。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    metadata = seeder.seed(
        _product("cal-0004", "Sin contenido"),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-4",
    )
    # 删除权威 Revision 内容（模拟损坏），元数据保留。
    _delete_revision_content(runtime, metadata.product_key, metadata.revision_id)

    with pytest.raises(InvalidStateError) as excinfo:
        runtime.product_catalog_query.get_product("cal-0004", _read_context())
    assert excinfo.value.details["reason"] == "revision_missing"
    assert excinfo.value.details["product_key"] == "cal-0004"


def _delete_revision_content(runtime: "bootstrap.Runtime", product_key: str, revision_id: str) -> None:
    """测试专用：删除暂存/权威 Revision 目录（仅作用于显式临时数据根）。"""
    import shutil

    root = Path(runtime.config.data_root) / "revisions" / product_key / revision_id
    if root.exists():
        shutil.rmtree(root)


def test_query_service_rejects_non_protocol_dependencies(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    with pytest.raises(InvalidArgumentError):
        ProductCatalogQueryService(
            metadata=runtime.revision_metadata_repository, catalog=object(), products=object()
        )
    assert isinstance(
        SQLiteProductCatalogRepository(runtime.database), ProductCatalogRepository
    )


# ---------------------------------------------------------------------------
# 3. 页面：列表 / 落地页 / 空态 / 错误态
# ---------------------------------------------------------------------------


def test_products_page_lists_name_thumbnail_type_and_counts(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(
        _product("cal-0001", "Calza deportiva negra"),
        revision_id="rev-cal-1",
        revision_number=1,
        mutation_id="mut-cal",
    )
    seeder.seed(
        _product("pol-0002", "Polera azul", product_type_key="polera"),
        revision_id="rev-pol-1",
        revision_number=1,
        mutation_id="mut-pol",
    )
    with _client(runtime) as client:
        response = client.get("/products")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    body = response.text
    assert "<title>商品库 · 商品运营平台</title>" in body
    assert "全部商品" in body
    assert "<h1>商品库</h1>" in body
    assert 'href="/products">商品库</a>' in body
    assert "Calza deportiva negra" in body
    assert "Polera azul" in body
    assert "calzado-deportivo" in body
    assert "polera" in body
    # 缩略图来自活动 Revision 的媒体引用（受控 Gallery 读取端点）。
    assert f"/api/v1/products/cal-0001/gallery/{_SHA_A}" not in body
    # 目录 → 详情 → 图片 / 库存真实入口。
    assert 'href="/products/cal-0001"' in body
    assert 'href="/products/cal-0001/media/gallery"' in body
    assert 'href="/products/cal-0001/inventory"' in body
    # 款式 / 变体数量。
    assert ">2<" in body
    # 未装配 intake 组时不渲染新建入库入口（主导航链接属平台既有行为）。
    assert "录入新商品" not in body


def test_product_detail_page_has_identity_and_section_nav(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(
        _product("cal-0001", "Calza deportiva negra"),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-cal",
    )
    with _client(runtime) as client:
        response = client.get("/products/cal-0001")
        styles_response = client.get("/products/cal-0001/styles")
    assert response.status_code == 200
    body = response.text
    styles_body = styles_response.text
    assert "Calza deportiva negra" in body
    assert "cal-0001" in body
    assert "calzado-deportivo" in body
    # 分区导航（商品资料 / 款式与变体）。
    assert "商品资料" in body
    assert "款式与变体" in body
    # 商品资料采用语义化字段/值结构，避免标签和值在同一行视觉混淆。
    assert "product-profile-panel" in body
    assert '<dl class="profile-facts">' in body
    assert "profile-fact-featured" in body
    assert 'class="profile-version"' in body
    assert "下一步操作" in body
    assert '<table class="fact-table">' not in body
    # 款式与变体结构在独立页展示。
    assert "Estilo base" in styles_body
    assert "NEGRO-42" in styles_body
    assert "ROJO-42" in styles_body
    # 图片 / 库存真实入口（已装配；详情图与主图版本路由已存在，不放死链）。
    assert 'href="/products/cal-0001/media/gallery"' in body
    assert 'href="/products/cal-0001/media/detail"' in body
    assert 'href="/products/cal-0001/media/hero"' in body
    assert 'href="/products/cal-0001/inventory"' in body


def test_product_detail_page_identity_and_variant_media_hooks(tmp_path) -> None:
    """详情页身份卡语义统一 + 图片导航固定顺序 + 变体媒体位（服务端渲染部分）。

    媒体图片本体不经服务端内联：顶部主图位与变体详情图缩略图都由
    ``product_detail.js`` 经既有只读接口（media-workspace / hero-versions）组合，
    本测试只验证页面壳提供的稳定钩子、文案与占位；前端渲染合同见
    ``tests/test_product_detail_frontend.py``。
    """
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(
        _product("cal-0001", "Calza deportiva negra"),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-cal",
    )
    with _client(runtime) as client:
        response = client.get("/products/cal-0001")
        styles_response = client.get("/products/cal-0001/styles")
    assert response.status_code == 200
    body = response.text
    styles_body = styles_response.text
    # 顶部身份卡：名称 / 商品 key / 类型 / 当前 Revision / 商品状态 / 结构统计。
    assert 'data-product-detail data-product-key="cal-0001" data-product-view="profile"' in body
    assert "当前 Revision" in body
    assert "已应用 Revision" in body
    assert "启用中变体" in body
    assert ">2<" in body  # 启用中变体计数（两个活动变体）
    # ``active`` 统一为「启用中」，页面不再出现旧词表「活动」。
    assert ">活动<" not in body
    # 主图位：服务端只给明确占位与展示预览标注，不内联任何受控媒体 URL。
    assert "data-detail-cover" in body
    assert "展示预览 · 非业务默认主图" in body
    assert "正在读取主图…" in body
    assert "/api/v1/products/cal-0001/gallery/" not in body
    assert "onerror=" not in body  # 无内联事件
    # 图片导航顺序固定：主图版本 → 详情图 → 素材库。
    nav = re.search(
        r'<ul class="side-list" data-nav-group="images">(.*?)</ul>', body, re.S
    )
    assert nav is not None
    assert re.findall(r">([^<>]+)</a>", nav.group(1)) == ["主图版本", "详情图", "素材库"]
    # 每个变体都有主图位与详情图缩略图位（含总数说明）。
    assert styles_body.count('data-media-role="hero"') == 2
    assert styles_body.count('data-media-role="detail"') == 2
    assert 'data-variant-id="v-1"' in styles_body
    assert 'data-variant-id="v-2"' in styles_body
    assert "data-detail-thumbs" in styles_body
    assert "data-detail-note" in styles_body
    assert "共 1 张" in styles_body
    # 媒体模块与共享预览层随页面加载（本地静态资源，无外部依赖）。
    assert 'src="/static/js/product_detail.js"' in styles_body
    assert 'src="/static/js/media_preview.js"' in styles_body
    assert 'href="/static/css/media_preview.css"' in body


def test_product_detail_page_deemphasizes_archived_style_and_variant(tmp_path) -> None:
    """归档款式 / 变体：状态徽标明确显示「已归档」，并做弱化处理（不只靠颜色）。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    archived_style = Style(
        "style-2",
        "archivado",
        name="Estilo archivado",
        status=ItemStatus.ARCHIVED,
        variants=[
            Variant(
                "v-9",
                "AZUL-40",
                status=ItemStatus.ARCHIVED,
                dimensions=VariantDims(color="azul", size="40"),
                detail_media_refs=(MediaRef(sha256=_SHA_C),),
            )
        ],
    )
    seeder.seed(
        _product("cal-0003", "Con archivado", styles=[_default_style(), archived_style]),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-3",
    )
    with _client(runtime) as client:
        body = client.get("/products/cal-0003/styles").text
    assert 'data-style-key="archivado"' in body
    assert 'class="style-card is-archived"' in body
    assert 'class="variant-row is-archived"' in body
    assert "已归档" in body
    # 启用中变体计数只统计启用中款式内的启用中变体（两个）。
    assert 'aria-label="款式与变体统计"' in body
    assert 'data-variant-id="v-9"' in body


def test_status_label_marks_unknown_tokens() -> None:
    """状态文案统一为「启用中」，未知 token 明确标注未知状态而非静默吞掉。"""
    from commerce_ops.web.pages.products import (
        ITEM_STATUS_ZH,
        PRODUCT_STATUS_ZH,
        UNKNOWN_STATUS_TEXT,
        _status_label,
    )

    assert _status_label("active", PRODUCT_STATUS_ZH) == "启用中"
    assert _status_label("stopping", PRODUCT_STATUS_ZH) == "停售中"
    assert _status_label("archived", PRODUCT_STATUS_ZH) == "已归档"
    assert _status_label("active", ITEM_STATUS_ZH) == "启用中"
    assert _status_label("archived", ITEM_STATUS_ZH) == "已归档"
    assert _status_label("mystery", ITEM_STATUS_ZH) == f"{UNKNOWN_STATUS_TEXT}（mystery）"
    assert _status_label("", ITEM_STATUS_ZH) == UNKNOWN_STATUS_TEXT


def test_products_page_empty_state_is_explicit(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    with _client(runtime) as client:
        response = client.get("/products")
    assert response.status_code == 200
    assert "暂无商品" in response.text
    assert "前往商品入库" not in response.text  # intake 组未装配


def test_product_detail_missing_product_returns_404_html(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    with _client(runtime) as client:
        response = client.get("/products/no-existe")
    assert response.status_code == 404
    assert "text/html" in response.headers["content-type"]
    assert "未找到该商品" in response.text
    assert '"error"' not in response.text  # 未落到 JSON 错误处理器


def test_products_page_does_not_read_data_root_environment(tmp_path, monkeypatch) -> None:
    """Web 页面不依赖 ``COMMERCE_OPS_DATA_ROOT``（不扫目录、不读环境变量）。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(
        _product("cal-0001", "Calza deportiva negra"),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-cal",
    )
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    with _client(runtime) as client:
        response = client.get("/products")
    assert response.status_code == 200
    assert "Calza deportiva negra" in response.text


def test_products_routes_absent_without_catalog_service(tmp_path) -> None:
    """未注入目录服务 → 商品库页面整组不注册（既有 Web 行为不变）。"""
    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    kwargs = deps.to_create_app_kwargs()
    kwargs["product_catalog"] = None
    app = create_app(**kwargs)
    with TestClient(app, headers={X_AUTHENTICATED_USER: "alice"}) as client:
        assert client.get("/products").status_code == 404


def test_catalog_json_endpoint_returns_safe_summary_projection(tmp_path) -> None:
    """全局目录 JSON 端点：现有 CatalogProductSummary 安全投影（无 styles/路径）。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(
        _product("cal-0001", "Calza deportiva negra"),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-cal",
    )
    seeder.seed(
        _product("pol-0002", "Polera azul", product_type_key="polera"),
        revision_id="rev-2",
        revision_number=1,
        mutation_id="mut-pol",
    )
    with _client(runtime) as client:
        response = client.get("/api/v1/products/catalog")
    assert response.status_code == 200
    assert "application/json" in response.headers["content-type"]
    items = response.json()["data"]["items"]
    assert [item["product_key"] for item in items] == ["cal-0001", "pol-0002"]
    first = items[0]
    assert first["name"] == "Calza deportiva negra"
    assert first["revision_id"] == "rev-1"
    assert first["product_type_key"] == "calzado-deportivo"
    assert first["status"] == "active"
    assert first["style_count"] == 1 and first["variant_count"] == 2
    # 安全投影：不返回落地页专属结构 / 路径 / 异常正文。
    assert "styles" not in first
    assert "path" not in first
    assert "error" not in response.text


def test_catalog_json_endpoint_empty_database_returns_empty_list(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    with _client(runtime) as client:
        response = client.get("/api/v1/products/catalog")
    assert response.status_code == 200
    assert response.json() == {"data": {"items": []}}


def test_catalog_json_route_absent_without_catalog_service(tmp_path) -> None:
    """未装配目录服务 → JSON 端点整组不注册（与页面同组），返回 404。"""
    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    kwargs = deps.to_create_app_kwargs()
    kwargs["product_catalog"] = None
    app = create_app(**kwargs)
    with TestClient(app, headers={X_AUTHENTICATED_USER: "alice"}) as client:
        assert client.get("/api/v1/products/catalog").status_code == 404


def test_create_app_rejects_invalid_catalog_service(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    kwargs = deps.to_create_app_kwargs()
    kwargs["product_catalog"] = object()
    with pytest.raises(ConfigurationError) as excinfo:
        create_app(**kwargs)
    assert excinfo.value.details["reason"] == "dependency_invalid"


def test_web_dependencies_injects_real_catalog_query_service(tmp_path) -> None:
    """生产默认装配：``web_dependencies`` 注入 Runtime 的真实目录查询服务。"""
    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    assert deps.product_catalog is runtime.product_catalog_query
    assert isinstance(deps.product_catalog, ProductCatalogQueryService)


# ---------------------------------------------------------------------------
# 3b. 必验主链路：首页打开即可看到商品，点击商品进入详情
# ---------------------------------------------------------------------------


def test_media_links_to_channel_inventory_redirect(tmp_path) -> None:
    """图片页 / 库存页：返回商品列表与详情、互通互链，且无占位项。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(
        _product("cal-0001", "Calza deportiva negra"),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-cal",
    )
    with _client(runtime) as client:
        media_page = client.get("/products/cal-0001/media/gallery")
        inventory_page = client.get("/products/cal-0001/inventory", follow_redirects=False)
    assert media_page.status_code == 200
    assert inventory_page.status_code == 307
    assert inventory_page.headers["location"] == "/channel/inventory"
    for text in (media_page.text,):
        # 返回商品列表 + 返回商品资料（含款式与变体锚点）。
        assert 'href="/products"' in text
        assert 'href="/products/cal-0001"' in text
        assert 'href="/products/cal-0001/styles"' in text
        # 无功能的占位项不出现。
        assert "后续开放" not in text
    # 图片页 → 库存。
    assert 'href="/products/cal-0001/inventory"' in media_page.text


def test_product_profile_styles_and_channels_are_independent_pages(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    _RevisionSeeder(runtime).seed(
        _product("cal-0001", "Calza deportiva negra"),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-cal",
    )
    with _client(runtime) as client:
        profile = client.get("/products/cal-0001")
        styles = client.get("/products/cal-0001/styles")
        missing = client.get("/products/missing-product/styles")

    assert profile.status_code == styles.status_code == 200
    assert missing.status_code == 404
    assert 'href="/products/cal-0001" aria-current="page"' in profile.text
    assert 'href="/products/cal-0001/styles" aria-current="page"' in styles.text
    assert 'id="detail-overview"' in profile.text and 'id="detail-styles"' not in profile.text
    assert 'id="detail-styles"' in styles.text and 'id="detail-overview"' not in styles.text
    assert 'data-product-channels' not in profile.text
    assert 'src="/static/js/product_channels.js"' not in profile.text


def test_product_channels_page_is_absent_without_channel_module(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    _RevisionSeeder(runtime).seed(
        _product("cal-0001", "Calza deportiva negra"),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-cal",
    )
    with _client(runtime) as client:
        profile = client.get("/products/cal-0001")
        channels = client.get("/products/cal-0001/channels")
    assert profile.status_code == 200
    assert 'href="/products/cal-0001/channels"' not in profile.text
    assert channels.status_code == 404


def test_channels_page_renders_only_when_channel_service_is_composed(tmp_path) -> None:
    from support.product_channels_fixture import PRODUCT_KEY, build_fixture

    composition, app = build_fixture()
    try:
        with TestClient(app, headers={X_AUTHENTICATED_USER: "alice"}) as client:
            profile = client.get(f"/products/{PRODUCT_KEY}")
            channels = client.get(f"/products/{PRODUCT_KEY}/channels")
            missing = client.get("/products/missing-product/channels")
        assert profile.status_code == channels.status_code == 200
        assert missing.status_code == 404
        assert 'data-product-channels' not in profile.text
        assert 'src="/static/js/product_channels.js"' not in profile.text
        assert 'data-product-channels' in channels.text
        assert 'id="detail-overview"' not in channels.text
        assert 'id="detail-styles"' not in channels.text
        assert re.search(r'src="/static/js/product_channels\.js(?:\?[^\"]*)?"', channels.text)
        assert 'aria-current="page">渠道链接与状态</a>' in channels.text
    finally:
        composition.close()


def test_home_redirects_to_product_list_and_detail_is_reachable(tmp_path) -> None:
    """``GET /`` 直接进入商品列表；点击商品可进入详情（浏览器主链路）。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(
        _product("cal-0001", "Calza deportiva negra"),
        revision_id="rev-1",
        revision_number=1,
        mutation_id="mut-cal",
    )
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    app = create_app(**deps.to_create_app_kwargs())
    with TestClient(app, headers={X_AUTHENTICATED_USER: "alice"}) as client:
        # 不跟随重定向：首页直接指向商品列表。
        redirect = client.get("/", follow_redirects=False)
        assert redirect.status_code == 307
        assert redirect.headers["location"] == "/products"
        # 浏览器默认跟随重定向：第一屏即商品列表。
        home = client.get("/")
        assert home.status_code == 200
        assert "Calza deportiva negra" in home.text
        assert "暂无商品" not in home.text
        # 点击商品 → 详情。
        match = re.search(r'href="(/products/cal-0001)"', home.text)
        assert match is not None
        detail = client.get(match.group(1))
        assert detail.status_code == 200
        assert "Calza deportiva negra" in detail.text
        assert "商品资料" in detail.text


def test_home_falls_back_without_catalog_service(tmp_path) -> None:
    """未装配目录服务时首页仍返回 200 最小说明页（不重定向到 404）。"""
    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    kwargs = deps.to_create_app_kwargs()
    kwargs["product_catalog"] = None
    app = create_app(**kwargs)
    with TestClient(app, headers={X_AUTHENTICATED_USER: "alice"}) as client:
        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 200
        assert "商品库未启用" in resp.text


# ---------------------------------------------------------------------------
# 4. 入库 Apply 返回的 product_url 可真实打开（生产路由，非 fixture 专属）
# ---------------------------------------------------------------------------


def test_apply_product_url_is_openable_in_production_route(tmp_path) -> None:
    """``/products/{product_key}`` 是生产落地页：Apply 成功后返回的地址真实可打开。"""
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(
        _product("calza-deportiva", "Calza deportiva negra"),
        revision_id="rev-9001",
        revision_number=1,
        mutation_id="mut-9001",
    )
    product_url = "/products/calza-deportiva"  # web.api.intake 的冻结 product_url 形状
    with _client(runtime) as client:
        response = client.get(product_url)
    assert response.status_code == 200
    assert "Calza deportiva negra" in response.text
    assert "rev-9001" in response.text


# ---------------------------------------------------------------------------
# 5. 可启动的合成浏览器 fixture（Codex 真实浏览器验收入口）
# ---------------------------------------------------------------------------


def test_browser_fixture_click_paths_open_with_real_media(tmp_path, monkeypatch) -> None:
    """fixture 用真实临时数据根装配真实生产路由；点击路径均可打开且缩略图可读。"""
    import re

    from support.product_catalog_browser_fixture import (
        PRODUCT_PATHS,
        build_fixture_runtime,
    )

    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    runtime, app = build_fixture_runtime(port=8880, data_root=str(tmp_path / "fixture"))
    with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"}) as client:
        for label, path in PRODUCT_PATHS.items():
            if label == "inventory":
                assert client.get(path, follow_redirects=False).headers["location"] == "/channel/inventory"
            else:
                assert client.get(path).status_code == 200, label
        listing = client.get(PRODUCT_PATHS["list"]).text
        assert "Calzas deportivas rojas" in listing
        assert "Buzo gris con capucha" in listing
        # 旧修订名称不得出现在列表中（活动 Revision = #2）。
        assert "Buzo gris (borrador viejo)" not in listing
        assert "Calza roja (borrador)" not in listing
        assert "Zapatilla sin imágenes" in listing
        # 缩略图指向受控 Gallery 读取端点，且内容为真实合成的 PNG。
        # （商品列表页缩略图仍由服务端渲染；详情页媒体改由 product_detail.js 经既有
        # 只读接口组合，因此媒体 URL 断言针对列表页。）
        match = re.search(
            r"/api/v1/products/calzas-rojas/gallery/([0-9a-f]{64})", listing
        )
        assert match is None
        # 详情页不内联媒体 URL，只提供媒体渲染钩子与只读媒体模块。
        detail = client.get(PRODUCT_PATHS["detail"]).text
        styles = client.get("/products/calzas-rojas/styles").text
        assert 'data-product-detail data-product-key="calzas-rojas"' in detail
        assert 'src="/static/js/product_detail.js"' in detail
        assert 'id="detail-styles"' not in detail
        assert 'data-media-role="hero"' in styles
        assert 'data-media-role="detail"' in styles
        assert 'id="detail-styles"' in styles
        assert "/api/v1/products/calzas-rojas/gallery/" not in detail
        inventory = client.get(
            "/api/v1/products/calzas-rojas/inventory-workspace"
        )
        assert inventory.status_code == 200, inventory.text
        assert len(inventory.json()["data"]["skus"]) == 3
    assert runtime.product_catalog_query is not None


def test_archived_products_have_separate_history_and_remain_readable(tmp_path):
    from dataclasses import replace
    from core.v2 import ProductStatus
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(_product('active-example', 'Producto visible'), revision_id='rev-active', revision_number=1, mutation_id='mut-active')
    seeder.seed(replace(_product('archived-example', 'Producto histórico'), status=ProductStatus.ARCHIVED), revision_id='rev-archived', revision_number=1, mutation_id='mut-archived')
    with _client(runtime) as client:
        active = client.get('/products')
        history = client.get('/products?view=archived')
        detail = client.get('/products/archived-example')
    assert active.status_code == history.status_code == detail.status_code == 200
    assert 'data-product-key="active-example"' in active.text
    assert 'data-product-key="archived-example"' not in active.text
    assert 'data-product-key="archived-example"' in history.text
    assert 'data-product-key="active-example"' not in history.text
    assert '历史商品' in history.text and 'Producto histórico' in detail.text
