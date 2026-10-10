"""S7-01g5 ``ProductCorePlanMediaSelectionResolver`` 定向测试（先写后实现）。

覆盖（代表性正反例，不做 fuzz；全部使用内存合成只读数据源，不访问网络/文件/
渠道/正式运行态）：

- 构造门禁与纯度：``ProductRevisionReader`` / ``HeroVersionReader`` 依赖显式
  注入（None / 缺方法对象拒绝）；模块导入与构造零文件 IO；源码无旁路/IO token。
- 解析语义：每 plan member 恰一张主图（hero ordinal 0，来自该 member **对应**
  已批准 hero 版本对该 Variant 的绑定）+ 独立有序详情图（源 Revision 该 Variant
  ``detail_media_refs`` 原序，ordinal 从 0 递增）；hero refs 单引用共享
  （variations）与按 members 顺序一一对应（per-sku）两种布局；同一媒体跨
  Variant 复用（详情图共享 sha、hero 绑定共享 sha）各自独立成条；``media_id``
  == ``sha256``（内容寻址唯一媒体身份）；ARCHIVED 属已批准版本可解析。
- 归属与漂移 fail-closed：plan 非 ListingPlan、源 Revision 缺失 / 类型违约 /
  product_key 漂移、member Variant 缺失 / 无 SKU / SKU 归属不符、hero 版本缺失 /
  类型违约 / 其它 Product / DRAFT 未批准 / 成员 Variant 缺绑定（缺主图）、Variant
  无详情图、refs 空 / 数量无法归属 —— 一律稳定 ``CommerceOpsError``（message
  静态、details 只含固定 field+reason），**绝不返回部分选择**。
- 真实 codec 链路：经 ``ProductCoreRevisionAdapter`` + ``encode_product_revision``
  canonical 快照严格解码后交给解析器，验证合成商品可完整往返。
- 确定性：同一计划重复解析（同实例 / 新实例）结果完全一致。
- 错误纪律：str/details/repr 不含本地路径、商品自由文本或 plan 业务值；依赖抛出
  的既有稳定错误原样透传、未知异常包装为稳定错误并保留 ``__cause__``。

只使用合成数据；不读取、不修改正式 workspace / secrets / state / logs / 媒体。
"""

from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path

import pytest

from core.v2 import (
    DEFAULT_KEY,
    InvalidArgumentError as CoreInvalidArgumentError,
    MediaRef,
    Product,
    SkuBasis,
    SkuRef,
    Style,
    Variant,
    VariantDims,
)

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.fixed_bundle import BundleComponent
from commerce_ops.adapters.product_core.channel_media_selection import (
    HeroVersionReader,
    ProductCorePlanMediaSelectionResolver,
    ProductRevisionReader,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media.hero import (
    HeroVersion,
    HeroVersionStatus,
)
from commerce_ops.application.product.hero import HeroVersionBinding

PRODUCT = "prod-camiseta"
OTHER_PRODUCT = "prod-otro"
REVISION = "rev-0001"
ACCOUNT = "ml-main-01"
PRODUCT_NAME = "Remera deportiva edición especial verano"

# 稳定 reason token（与适配器实现一致；改动须同步审核）。
R_DEPENDENCY_INVALID = "dependency_invalid"
R_PLAN_INVALID = "invalid_plan"
R_REVISION_NOT_FOUND = "revision_not_found"
R_PRODUCT_INVALID = "product_invalid"
R_PRODUCT_KEY_MISMATCH = "product_key_mismatch"
R_MEMBER_VARIANT_MISSING = "member_variant_missing"
R_VARIANT_SKU_MISSING = "variant_sku_missing"
R_MEMBER_SKU_MISMATCH = "member_sku_mismatch"
R_HERO_VERSION_NOT_FOUND = "hero_version_not_found"
R_HERO_VERSION_INVALID = "hero_version_invalid"
R_HERO_PRODUCT_MISMATCH = "hero_version_product_mismatch"
R_HERO_VERSION_NOT_APPROVED = "hero_version_not_approved"
R_HERO_BINDING_MISSING = "hero_binding_missing"
R_DETAIL_MEDIA_MISSING = "detail_media_missing"
R_HERO_REFS_EMPTY = "hero_refs_empty"
R_HERO_REFS_AMBIGUOUS = "hero_refs_ambiguous"
R_DEPENDENCY_FAILURE = "dependency_failure"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def sha_of(media: str) -> str:
    """由媒体标识派生稳定的 64 位小写 hex（测试合成，非真实内容哈希）。"""
    return hashlib.sha256(f"img:{media}".encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 合成只读数据源（内存；零文件 IO）
# ---------------------------------------------------------------------------


class FakeProductReader:
    """内存 ``ProductRevisionReader``；可注入异常与调用记录。"""

    def __init__(self, products: list[Product] | None = None) -> None:
        self._by_revision: dict[tuple[str, str], Product] = {}
        for product in products or ():
            self._by_revision[(product.product_key, REVISION)] = product
        self.calls: list[tuple[object, object]] = []
        self.raise_error: BaseException | None = None

    def get(self, product_key: str, revision_id: str) -> Product | None:
        self.calls.append((product_key, revision_id))
        if self.raise_error is not None:
            raise self.raise_error
        return self._by_revision.get((product_key, revision_id))


class FakeHeroReader:
    """内存 ``HeroVersionReader``；可注入异常与调用记录。"""

    def __init__(self, heroes: list[HeroVersion] | None = None) -> None:
        self._by_id = {hero.hero_version_id: hero for hero in heroes or ()}
        self.calls: list[str] = []
        self.raise_error: BaseException | None = None

    def get(self, hero_version_id: str) -> HeroVersion | None:
        self.calls.append(hero_version_id)
        if self.raise_error is not None:
            raise self.raise_error
        return self._by_id.get(hero_version_id)


class _MissingGet:
    """缺 get 方法的对象：不满足只读 reader Protocol。"""


# ---------------------------------------------------------------------------
# 合成领域对象构造
# ---------------------------------------------------------------------------


def sku_ref(internal: str, style_key: str, color: str) -> SkuRef:
    return SkuRef(internal_sku=internal,
                  basis=SkuBasis(style_key=style_key, color=color))


def make_variant(
    variant_id: str,
    variant_key: str,
    *,
    style_key: str,
    color: str,
    internal_sku: str | None,
    media: tuple[MediaRef, ...] = (),
) -> Variant:
    return Variant(
        variant_id=variant_id,
        variant_key=variant_key,
        dimensions=VariantDims(color=color),
        sku=(sku_ref(internal_sku, style_key, color)
             if internal_sku is not None else None),
        detail_media_refs=media,
    )


def base_product(**overrides: object) -> Product:
    """跨 style / 独立有序详情 / 跨 Variant 复用媒体的商品（结构合法）。

    变体与详情（顺序即冻结顺序）：
    - ``roja``（v-roja）：[A, B, C]
    - ``azul``（v-azul）：[C, A]（与 roja 复用 A/C，顺序独立）
    - ``gris``（v-gris，第二 style）：[D]
    """
    a, b, c, d = (sha_of(f"det-{x}") for x in ("a", "b", "c", "d"))
    defaults: dict[str, object] = {
        "product_id": "p-camiseta",
        "product_key": PRODUCT,
        "product_type_key": "polera",
        "adapter_version": "1",
        "name": PRODUCT_NAME,
        "styles": (
            Style(
                style_id="s-camiseta", style_key=DEFAULT_KEY, name="Camiseta",
                variants=(
                    make_variant("v-roja", "roja", style_key=DEFAULT_KEY,
                                 color="roja", internal_sku="ML-4001-ROJA",
                                 media=(MediaRef(a, "detalle-a.jpg"),
                                        MediaRef(b, "detalle-b.jpg"),
                                        MediaRef(c, "detalle-c.jpg"))),
                    make_variant("v-azul", "azul", style_key=DEFAULT_KEY,
                                 color="azul", internal_sku="ML-4001-AZUL",
                                 media=(MediaRef(c, "detalle-c.jpg"),
                                        MediaRef(a, "detalle-a.jpg"))),
                ),
            ),
            Style(
                style_id="s-segunda", style_key="segunda", name="Segunda",
                variants=(
                    make_variant("v-gris", "gris", style_key="segunda",
                                 color="gris", internal_sku="ML-4001-GRIS",
                                 media=(MediaRef(d, "detalle-d.jpg"),)),
                ),
            ),
        ),
    }
    defaults.update(overrides)
    return Product(**defaults)  # type: ignore[arg-type]


def hero_version(
    hero_version_id: str,
    *,
    product_key: str = PRODUCT,
    status: HeroVersionStatus = HeroVersionStatus.READY,
    bindings: tuple[tuple[str, str], ...] = (),
) -> HeroVersion:
    return HeroVersion(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=f"Heroe-{hero_version_id}",
        created_by="tester",
        created_at=t(1),
        status=status,
        bindings=tuple(HeroVersionBinding(variant_id, sha)
                       for variant_id, sha in bindings),
    )


def standard_heroes() -> list[HeroVersion]:
    """READY（两套独立绑定）/共享 hero / ARCHIVED / DRAFT / 他商品 / 缺绑定。"""
    main_bindings = (
        ("v-roja", sha_of("hero-main-roja")),
        ("v-azul", sha_of("hero-main-azul")),
        ("v-gris", sha_of("hero-main-gris")),
    )
    alt_bindings = (
        ("v-roja", sha_of("hero-alt-roja")),
        ("v-azul", sha_of("hero-alt-azul")),
        ("v-gris", sha_of("hero-alt-gris")),
    )
    return [
        hero_version("h-main", bindings=main_bindings),
        hero_version("h-alt", bindings=alt_bindings),
        hero_version(
            "h-shared",
            bindings=(
                ("v-roja", sha_of("hero-shared")),
                ("v-azul", sha_of("hero-shared")),
                ("v-gris", sha_of("hero-shared")),
            ),
        ),
        hero_version("h-arch", status=HeroVersionStatus.ARCHIVED,
                     bindings=(("v-roja", sha_of("hero-arch-roja")),)),
        hero_version("h-draft", status=HeroVersionStatus.DRAFT,
                     bindings=main_bindings),
        hero_version("h-other", product_key=OTHER_PRODUCT,
                     bindings=(("v-x", sha_of("hero-other")),)),
        hero_version("h-partial",
                     bindings=(("v-roja", sha_of("hero-main-roja")),)),
    ]


def resolver_with(
    products: list[Product] | None = None,
    heroes: list[HeroVersion] | None = None,
) -> tuple[ProductCorePlanMediaSelectionResolver, FakeProductReader,
          FakeHeroReader]:
    product_reader = FakeProductReader(products if products is not None
                                       else [base_product()])
    hero_reader = FakeHeroReader(heroes if heroes is not None
                                 else standard_heroes())
    resolver = ProductCorePlanMediaSelectionResolver(
        products=product_reader, heroes=hero_reader)
    return resolver, product_reader, hero_reader


def member(sku: str, variant_key: str) -> ch.PlanMember:
    return ch.PlanMember(internal_sku=sku, variant_key=variant_key,
                         price_clp=10990)


def plan(
    *members: ch.PlanMember,
    plan_id: str = "plan-1",
    product_key: str = PRODUCT,
    mode: ch.ListingMode = ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
    hero_refs: tuple[str, ...] = ("h-main",),
    packaging_id: str | None = None,
    packaging_version: int | None = None,
) -> ch.ListingPlan:
    return ch.ListingPlan(
        plan_id=plan_id,
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=ACCOUNT,
        product_key=product_key,
        source_revision_id=REVISION,
        listing_mode=mode,
        members=tuple(members),
        content=ch.ListingContent(
            category_id="MLU465187", title="Poleron Azul", description="Desc",
            attributes={"color": "azul"}),
        hero_version_refs=hero_refs,
        packaging_id=packaging_id,
        packaging_version=packaging_version,
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="mercado.adapter.v1",
        rules_version="rules.v3",
        schema_version="mercado.publish.v1",
        created_by="alice",
        created_at=t(1),
    )


def roja_member() -> ch.PlanMember:
    return member("ML-4001-ROJA", "roja")


def azul_member() -> ch.PlanMember:
    return member("ML-4001-AZUL", "azul")


def gris_member() -> ch.PlanMember:
    return member("ML-4001-GRIS", "gris")


def by_sku(selection: ch.PlanMediaSelection) -> dict[str, list[tuple[str, int,
                                                                    str, str]]]:
    """selection → sku → [(role, ordinal, media_id, sha256)]（装配顺序保留）。"""
    rows: dict[str, list[tuple[str, int, str, str]]] = {}
    for asset in selection.assets:
        rows.setdefault(asset.internal_sku, []).append(
            (asset.role.value, asset.ordinal, asset.media_id, asset.sha256))
    return rows


def detail_seq(*labels: str) -> list[tuple[str, int, str, str]]:
    return [("detail", i, sha_of(x), sha_of(x)) for i, x in
            enumerate(labels)]


def public_shell(exc: BaseException) -> str:
    """错误公开形态：str + details JSON（用于不泄漏断言）。"""
    import json
    public = exc.to_public() if hasattr(exc, "to_public") else {}
    return " ".join((str(exc), json.dumps(public, sort_keys=True)))


def without_sku(product: Product, variant_id: str) -> Product:
    """该 Variant 不携带 SkuRef（未分配 SKU）。"""
    import dataclasses
    styles = tuple(
        dataclasses.replace(
            s,
            variants=tuple(
                dataclasses.replace(v, sku=None)
                if v.variant_id == variant_id else v
                for v in s.variants))
        for s in product.styles)
    return dataclasses.replace(product, styles=styles)


def with_empty_details(product: Product, variant_id: str) -> Product:
    """该 Variant 详情图列表为空（少于 1 张详情图）。"""
    import dataclasses
    styles = tuple(
        dataclasses.replace(
            s,
            variants=tuple(
                dataclasses.replace(v, detail_media_refs=())
                if v.variant_id == variant_id else v
                for v in s.variants))
        for s in product.styles)
    return dataclasses.replace(product, styles=styles)


# --------------------------------------------------------------------------
# 纯度 / 依赖形态 / 表面
# --------------------------------------------------------------------------


def test_module_source_has_no_side_channel_or_path_tokens() -> None:
    """适配器源码不含旁路/副作用/IO token（与 S2-03B 同一纪律）。"""
    source = Path(__file__).resolve().parents[1] / (
        "src/commerce_ops/adapters/product_core/channel_media_selection.py")
    text = source.read_text(encoding="utf-8").lower()
    for banned in ("sqlite", "infrastructure", "import web", "import cli",
                   "pathlib", "subprocess", "os.environ", "sys.path",
                   "requests", "urllib", "socket", "shell=true", "open(",
                   "http"):
        assert banned not in text, banned


def test_protocols_are_runtime_checkable() -> None:
    """两个最小 reader Port 为 runtime_checkable Protocol（isinstance 复核）。"""
    assert isinstance(FakeProductReader(), ProductRevisionReader)
    assert isinstance(FakeHeroReader([]), HeroVersionReader)
    assert not isinstance(_MissingGet(), ProductRevisionReader)
    assert not isinstance(_MissingGet(), HeroVersionReader)


def test_requires_injected_dependencies() -> None:
    """构造门禁：缺 / 坏依赖稳定拒绝，不回显输入。"""
    with pytest.raises(InvalidArgumentError) as exc:
        ProductCorePlanMediaSelectionResolver(  # type: ignore[arg-type]
            products=None, heroes=FakeHeroReader([]))
    assert exc.value.details["reason"] == R_DEPENDENCY_INVALID
    with pytest.raises(InvalidArgumentError) as exc:
        ProductCorePlanMediaSelectionResolver(  # type: ignore[arg-type]
            products=FakeProductReader(), heroes=_MissingGet())
    assert exc.value.details["reason"] == R_DEPENDENCY_INVALID


def test_resolve_rejects_non_plan() -> None:
    resolver, _, _ = resolver_with()
    for bad in (None, "plan", object(), {}):
        with pytest.raises(InvalidArgumentError) as exc:
            resolver.resolve_media_selection(bad)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == R_PLAN_INVALID
        assert exc.value.details == {"field": "plan", "reason": R_PLAN_INVALID}


# --------------------------------------------------------------------------
# 成功解析：共享单 ref（variations）覆盖多 style/variant
# --------------------------------------------------------------------------


def test_variations_shared_hero_resolves_all_members() -> None:
    """单 Listing 共享 ref：每个 member 恰 hero(0) + 原序 detail(0..n-1)。"""
    resolver, product_reader, hero_reader = resolver_with()
    p = plan(roja_member(), azul_member(), gris_member(),
             mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
             hero_refs=("h-main",))
    selection = resolver.resolve_media_selection(p)
    # 身份绑定：身份字段来自 plan。
    assert selection.plan_id == p.plan_id
    assert selection.source_revision_id == REVISION
    assert selection.channel_account_key == ACCOUNT
    assert selection.skus == ("ML-4001-AZUL", "ML-4001-GRIS",
                              "ML-4001-ROJA")  # canonical sku 升序
    rows = by_sku(selection)
    # hero：恰一条、ordinal 0、media_id == sha256、来自 h-main 对自身 Variant
    # 的绑定（同一版本内每 member 各取各的图）。
    assert rows["ML-4001-ROJA"][0] == ("hero", 0, sha_of("hero-main-roja"),
                                       sha_of("hero-main-roja"))
    assert rows["ML-4001-AZUL"][0] == ("hero", 0, sha_of("hero-main-azul"),
                                       sha_of("hero-main-azul"))
    assert rows["ML-4001-GRIS"][0] == ("hero", 0, sha_of("hero-main-gris"),
                                       sha_of("hero-main-gris"))
    # detail：该 Variant 独立有序列表原序、ordinal 从 0 递增；跨 Variant 共享
    # 的同一 sha（A/C 同时出现在 roja 与 azul）各自独立成条。
    assert rows["ML-4001-ROJA"][1:] == detail_seq("det-a", "det-b", "det-c")
    assert rows["ML-4001-AZUL"][1:] == detail_seq("det-c", "det-a")
    assert rows["ML-4001-GRIS"][1:] == detail_seq("det-d")
    # hero-first + 每 (SKU, role) ordinal 唯一。
    for sku_rows in rows.values():
        roles = [row[0] for row in sku_rows]
        assert roles[0] == "hero"
        assert roles.count("hero") == 1
    # 只读调用次数：一次 Product 读取 + 每唯一 ref 一次 hero 读取。
    assert product_reader.calls == [(PRODUCT, REVISION)]
    assert hero_reader.calls == ["h-main"]


def test_per_sku_positional_refs_resolve_each_member() -> None:
    """每 SKU 独立 Listing：refs 顺序 == members 顺序，各用自身 ref 绑定。"""
    resolver, _, hero_reader = resolver_with()
    p = plan(roja_member(), gris_member(),
             mode=ch.ListingMode.ONE_LISTING_PER_SKU,
             hero_refs=("h-main", "h-alt"))
    selection = resolver.resolve_media_selection(p)
    rows = by_sku(selection)
    # roja ← h-main；gris ← h-alt（同一计划内不同 member 可不同主图版本）。
    assert rows["ML-4001-ROJA"][0][2] == sha_of("hero-main-roja")
    assert rows["ML-4001-GRIS"][0][2] == sha_of("hero-alt-gris")
    assert len(hero_reader.calls) == 2
    assert set(hero_reader.calls) == {"h-main", "h-alt"}


def test_single_ref_per_sku_mode_is_shared_across_members() -> None:
    """per-sku 计划也可共享单一版本（各 SKU 仍取各自 Variant 的绑定）。"""
    resolver, _, hero_reader = resolver_with()
    p = plan(roja_member(), azul_member(),
             mode=ch.ListingMode.ONE_LISTING_PER_SKU, hero_refs=("h-shared",))
    selection = resolver.resolve_media_selection(p)
    rows = by_sku(selection)
    # 同一媒体（同一 hero 图）跨 Variant 复用绑定 → 各 SKU 独立 hero 条目。
    assert rows["ML-4001-ROJA"][0] == ("hero", 0, sha_of("hero-shared"),
                                       sha_of("hero-shared"))
    assert rows["ML-4001-AZUL"][0] == ("hero", 0, sha_of("hero-shared"),
                                       sha_of("hero-shared"))
    assert hero_reader.calls == ["h-shared"]


def test_fixed_bundle_media_uses_frozen_gallery_hashes_without_hero_versions() -> None:
    resolver, product_reader, hero_reader = resolver_with()
    hero_sha, detail_sha = sha_of("bundle-hero"), sha_of("bundle-detail")
    bundle = ch.PlanMember(
        internal_sku=None,
        variant_key=None,
        price_clp=19990,
        sale_identity="bundle-v2",
        components=(
            BundleComponent("ML-4001-ROJA", 1),
            BundleComponent("ML-4001-AZUL", 1),
        ),
        packaging_kind="fixed_bundle",
        packaging_name="Pack mixto",
        hero_sha256=hero_sha,
        detail_sha256s=(detail_sha,),
    )
    fixed = plan(
        bundle,
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        hero_refs=(),
        packaging_id="bundle-config",
        packaging_version=2,
    )
    selection = resolver.resolve_media_selection(fixed)
    assert selection.skus == ()
    assert selection.sale_keys == ("bundle-v2",)
    assert tuple((asset.sale_key, asset.internal_sku, asset.sha256, asset.role.value)
                 for asset in selection.assets) == (
        ("bundle-v2", None, hero_sha, "hero"),
        ("bundle-v2", None, detail_sha, "detail"),
    )
    assert product_reader.calls == [(PRODUCT, REVISION)]
    assert hero_reader.calls == []


def test_archived_hero_version_is_resolvable() -> None:
    """ARCHIVED 属已批准版本（整理状态而非禁用），计划可引用并解析。"""
    resolver, _, _ = resolver_with()
    p = plan(roja_member(), hero_refs=("h-arch",))
    selection = resolver.resolve_media_selection(p)
    rows = by_sku(selection)
    assert rows["ML-4001-ROJA"][0] == ("hero", 0, sha_of("hero-arch-roja"),
                                       sha_of("hero-arch-roja"))


# --------------------------------------------------------------------------
# 确定性 / 重复调用
# --------------------------------------------------------------------------


def test_deterministic_across_calls_and_instances() -> None:
    """相同输入重复解析（同实例 / 新实例）结果完全一致（不可变 DTO ==）。"""
    resolver_a, _, _ = resolver_with()
    resolver_b, _, _ = resolver_with()
    p = plan(roja_member(), azul_member(), gris_member(), hero_refs=("h-main",))
    first = resolver_a.resolve_media_selection(p)
    second = resolver_a.resolve_media_selection(p)
    third = resolver_b.resolve_media_selection(p)
    assert second == first
    assert third == first
    assert second.assets == first.assets
    assert first.skus == ("ML-4001-AZUL", "ML-4001-GRIS", "ML-4001-ROJA")


# --------------------------------------------------------------------------
# 真实 codec 链路：ProductCoreRevisionAdapter（canonical 编码 + 严格解码）
# --------------------------------------------------------------------------


def test_resolves_through_strict_revision_decoder() -> None:
    """经 product-core canonical 编码 + 真实 Revision 适配器严格解码后解析。

    用 ``ProductCoreRevisionAdapter`` 生成 canonical RevisionSnapshot
    （product.json + media-manifest + 四方一致）并以其 ``get`` 作为注入 reader：
    严格解码先验证合成商品可完整往返，解析器随后照常消费解码 Product（详情媒体
    必属源 Revision 清单；manifest 一致性由解码器保证）。
    """
    from commerce_ops.adapters.product_core.revision_adapter import (
        ProductCoreRevisionAdapter,
    )
    from commerce_ops.application.contracts import RevisionSnapshot

    class SnapshotStore:
        """最小 RevisionSnapshotRepository：只供 make_snapshot + get。"""

        def __init__(self) -> None:
            self._rows: dict[tuple[str, str], RevisionSnapshot] = {}

        def plan(self, snapshot: object) -> object:
            raise AssertionError("must not be called")

        def stage(self, snapshot: object) -> object:
            raise AssertionError("must not be called")

        def get_staged(self, payload_ref: str) -> object | None:
            return None

        def promote(self, artifact: object) -> None:
            raise AssertionError("must not be called")

        def discard_staged(self, payload_ref: str) -> None:
            return None

        def get(self, product_key: str,
                revision_id: str) -> RevisionSnapshot | None:
            return self._rows.get((product_key, revision_id))

    product = base_product()
    store = SnapshotStore()
    adapter = ProductCoreRevisionAdapter(store)
    store._rows[(PRODUCT, REVISION)] = adapter.make_snapshot(product, REVISION)
    # 完整往返：严格解码（canonical 字节 / core.v2 结构 / 四方一致）。
    decoded = adapter.get(PRODUCT, REVISION)
    assert isinstance(decoded, Product)
    assert decoded.product_key == PRODUCT
    # 解析器直接以该适配器为只读 reader（真实组合形态）。
    resolver = ProductCorePlanMediaSelectionResolver(
        products=adapter,  # type: ignore[arg-type]
        heroes=FakeHeroReader(standard_heroes()),
    )
    selection = resolver.resolve_media_selection(
        plan(roja_member(), azul_member(), gris_member(),
             hero_refs=("h-main",)))
    rows = by_sku(selection)
    assert rows["ML-4001-ROJA"][0][2] == sha_of("hero-main-roja")
    assert [row[2] for row in rows["ML-4001-ROJA"][1:]] == [
        sha_of(x) for x in ("det-a", "det-b", "det-c")]
    assert [row[2] for row in rows["ML-4001-AZUL"][1:]] == [
        sha_of(x) for x in ("det-c", "det-a")]


# --------------------------------------------------------------------------
# 失败：数据缺失 / 漂移 / 未批准版本（稳定错误，绝不部分选择）
# --------------------------------------------------------------------------


def test_source_revision_missing_blocks() -> None:
    resolver, _, _ = resolver_with(products=[], heroes=[])
    with pytest.raises(NotFoundError) as exc:
        resolver.resolve_media_selection(plan(roja_member()))
    assert exc.value.details["reason"] == R_REVISION_NOT_FOUND


def test_product_key_drift_blocks() -> None:
    """reader 返回的 Product 与请求 product_key 不一致（身份漂移）→ 阻断。"""
    other = base_product(product_id="p-otro", product_key=OTHER_PRODUCT,
                         name="Otra prenda cualquiera")

    class DriftingReader:
        """无视请求键、返回另一商品的 reader（模拟解码身份漂移）。"""

        def get(self, product_key: str, revision_id: str) -> Product:
            return other

    resolver = ProductCorePlanMediaSelectionResolver(
        products=DriftingReader(), heroes=FakeHeroReader(standard_heroes()))
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(plan(roja_member()))
    assert exc.value.details["reason"] == R_PRODUCT_KEY_MISMATCH
    assert PRODUCT_NAME not in public_shell(exc.value)


def test_product_type_drift_blocks() -> None:
    resolver, product_reader, _ = resolver_with()
    product_reader._by_revision[(PRODUCT, REVISION)] = "not-a-product"  # type: ignore[assignment]
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(plan(roja_member()))
    assert exc.value.details["reason"] == R_PRODUCT_INVALID


def test_member_variant_missing_blocks() -> None:
    resolver, _, _ = resolver_with()
    p = plan(member("ML-4001-ROJA", "no-such-variant"))
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_MEMBER_VARIANT_MISSING
    assert "no-such-variant" not in public_shell(exc.value)


def test_member_sku_mismatch_blocks() -> None:
    """member SKU 与其 Variant 的分配 SKU 不一致（归属漂移）→ 阻断。"""
    resolver, _, _ = resolver_with()
    p = plan(member("ML-9999-OTRO", "roja"))
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_MEMBER_SKU_MISMATCH
    assert "ML-9999-OTRO" not in public_shell(exc.value)


def test_variant_without_sku_blocks() -> None:
    resolver, _, _ = resolver_with(
        products=[without_sku(base_product(), "v-azul")])
    p = plan(roja_member(), azul_member(), hero_refs=("h-main",))
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_VARIANT_SKU_MISSING


def test_hero_version_missing_blocks() -> None:
    resolver, _, _ = resolver_with()
    p = plan(roja_member(), hero_refs=("h-no-such",))
    with pytest.raises(NotFoundError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_HERO_VERSION_NOT_FOUND
    assert "h-no-such" not in public_shell(exc.value)


def test_hero_version_other_product_blocks() -> None:
    resolver, _, _ = resolver_with()
    p = plan(roja_member(), hero_refs=("h-other",))
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_HERO_PRODUCT_MISMATCH


def test_draft_hero_version_blocks() -> None:
    """未批准（DRAFT）主图版本阻断解析，不回显版本名/身份。"""
    resolver, _, _ = resolver_with()
    p = plan(roja_member(), hero_refs=("h-draft",))
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_HERO_VERSION_NOT_APPROVED
    rendered = public_shell(exc.value)
    assert "Heroe" not in rendered
    assert "h-draft" not in rendered
    assert rendered.count("hero_version_not_approved") == 1


def test_member_lacking_hero_binding_blocks() -> None:
    """member 的 Variant 在所对应版本无绑定（缺主图）→ 阻断。"""
    resolver, _, _ = resolver_with()
    p = plan(azul_member(), hero_refs=("h-partial",))  # 只绑了 roja
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_HERO_BINDING_MISSING


def test_variant_without_detail_media_blocks() -> None:
    """少于 1 张详情图 → 整体阻断（不返回覆盖前序成员的 partial selection）。"""
    resolver, _, _ = resolver_with(
        products=[with_empty_details(base_product(), "v-azul")])
    p = plan(roja_member(), azul_member(), hero_refs=("h-main",))
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_DETAIL_MEDIA_MISSING


def test_empty_hero_refs_block() -> None:
    resolver, _, _ = resolver_with()
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(plan(roja_member(), hero_refs=()))
    assert exc.value.details["reason"] == R_HERO_REFS_EMPTY


def test_ambiguous_hero_refs_block() -> None:
    """refs 数量既非 1 也非 members 数 → member 归属不明，fail-closed。"""
    resolver, _, _ = resolver_with()
    p = plan(roja_member(), azul_member(), gris_member(),
             hero_refs=("h-main", "h-alt"))
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_HERO_REFS_AMBIGUOUS


# --------------------------------------------------------------------------
# 依赖失败：既有稳定错误透传 / 未知异常稳定包装
# --------------------------------------------------------------------------


def test_unknown_dependency_exception_wrapped_stably() -> None:
    """未知异常（含 product-core 域错误）包装为稳定错误并保留 __cause__。"""
    resolver, product_reader, _ = resolver_with()
    product_reader.raise_error = CoreInvalidArgumentError(
        "boom: real internal text must stay hidden")
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(plan(roja_member()))
    assert exc.value.details["reason"] == R_DEPENDENCY_FAILURE
    assert "boom" not in public_shell(exc.value)
    assert isinstance(exc.value.__cause__, CoreInvalidArgumentError)


def test_known_errors_passthrough_unchanged() -> None:
    """依赖抛出的既有稳定 CommerceOpsError 原样透传（不回显正文）。"""
    resolver, _, hero_reader = resolver_with()
    hero_reader.raise_error = NotFoundError(
        "stable passthrough",
        details={"field": "heroes", "reason": "hero_version_not_found"})
    with pytest.raises(NotFoundError) as exc:
        resolver.resolve_media_selection(plan(roja_member()))
    assert exc.value.details["reason"] == R_HERO_VERSION_NOT_FOUND
    assert exc.value.message == "stable passthrough"


def test_hero_reader_type_drift_blocks() -> None:
    """hero reader 返回非 HeroVersion → 类型违约阻断。"""
    resolver, _, hero_reader = resolver_with()
    hero_reader._by_id["h-bad"] = "not-a-version"  # type: ignore[assignment]
    p = plan(roja_member(), hero_refs=("h-bad",))
    with pytest.raises(InvalidStateError) as exc:
        resolver.resolve_media_selection(p)
    assert exc.value.details["reason"] == R_HERO_VERSION_INVALID


# --------------------------------------------------------------------------
# 错误不泄漏：自由文本 / 业务值不进入任何公开输出
# --------------------------------------------------------------------------


def test_errors_carry_no_business_values() -> None:
    """str/details/repr 不含本地路径、商品自由文本或 plan 业务值。"""
    resolver, _, _ = resolver_with()
    scenarios = (
        lambda: plan(roja_member(), hero_refs=("h-draft",)),
        lambda: plan(member("ML-9999-OTRO", "roja")),
        lambda: plan(roja_member(), hero_refs=("h-no-such",)),
        lambda: plan(member("ML-4001-ROJA", "missing-var")),
        lambda: plan(azul_member(), hero_refs=("h-partial",)),
    )
    for scenario in scenarios:
        with pytest.raises(CommerceOpsError) as exc_info:
            resolver.resolve_media_selection(scenario())
        exc = exc_info.value
        rendered = public_shell(exc)
        assert PRODUCT_NAME not in rendered
        assert "ML-" not in rendered
        assert "h-draft" not in rendered and "missing-var" not in rendered
        assert set(exc.details) == {"field", "reason"}
        assert isinstance(exc.details["field"], str)
        assert isinstance(exc.details["reason"], str)
        assert repr(exc).startswith(type(exc).__name__)
