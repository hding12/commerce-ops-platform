"""渠道销售包装浏览器合成 fixture。

它复用 channel/browser_fixture 的真实临时 SQLite、Product/库存查询、计划与售价
Application 服务、假渠道 Adapter；只有包装目录读取是合成响应。浏览器可在单件、
3 件装与 5 件装之间切换，并分别核对售价作用域和绑定主图。此 fixture 不是销售包装
服务一致性测试，也不会请求真实平台。

启动：

    uv run --project commerce-ops python \
      commerce-ops/tests/support/sales_packaging_channel_fixture.py --port 8897

打开 http://127.0.0.1:8897/channel/plans/new 。
Hero 列表中的绑定使用合成 SHA256，仅供包装主图覆盖校验；不会写入媒体 bytes，也不覆盖实际图片上传流程。
"""

from __future__ import annotations

import argparse
import atexit
import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

_TEST_ROOT = Path(__file__).resolve().parents[1]
if str(_TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEST_ROOT))

from commerce_ops.application.contracts import Capability, ExecutionContext, InvalidStateError  # noqa: E402
from commerce_ops.application.media.hero import HeroVersionStatus  # noqa: E402
from commerce_ops.application.media.hero_query_service import HeroBindingView, HeroVersionView  # noqa: E402
from commerce_ops.application.channel.media_preparation import (  # noqa: E402
    MediaRole,
    PlanMediaAssetRef,
    build_media_selection,
)
from commerce_ops.web import FixedUserAccessResolver, create_app  # noqa: E402
from fixtures.channel import browser_fixture as channel_fixture  # noqa: E402


class SyntheticPackagingService:
    """仅供此 fixture 使用的包装只读目录；售价/计划仍走真实 Application 服务。"""

    def __init__(self, *, include_fixed_bundle: bool = False) -> None:
        self.include_fixed_bundle = include_fixed_bundle

    _ITEMS = (
        {
            "packaging_id": "pkg-rojas-3",
            "product_key": channel_fixture.PRODUCT_ROJAS,
            "units_per_sale": 3,
            "internal_skus": [channel_fixture.SKU_STD, channel_fixture.SKU_ROJ],
            "hero_version_id": channel_fixture.HERO_ML_1,
            "active": True,
            "version": 1,
        },
        {
            "packaging_id": "pkg-rojas-5",
            "product_key": channel_fixture.PRODUCT_ROJAS,
            "units_per_sale": 5,
            "internal_skus": [channel_fixture.SKU_STD, channel_fixture.SKU_ROJ],
            "hero_version_id": channel_fixture.HERO_PARIS_1,
            "active": True,
            "version": 1,
        },
    )

    def list(self, product_key: object, context: ExecutionContext) -> dict[str, object]:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise InvalidStateError("fixture packaging read requires a reader context")
        key = str(product_key)
        revision = {
            channel_fixture.PRODUCT_ROJAS: channel_fixture.REVISION_ROJAS,
            channel_fixture.PRODUCT_NEGRA: channel_fixture.REVISION_NEGRA,
        }.get(key)
        if revision is None:
            return {
                "product_key": key,
                "current_product_revision_id": "rev-unknown",
                "items": [],
                "unit_basis_blocked_reason": "unit_basis_unknown",
                "unit_basis_confirmation_required": True,
                "base_unit_confirmation_required": True,
                "can_write": False,
            }
        items = []
        if key == channel_fixture.PRODUCT_ROJAS:
            for template in self._ITEMS:
                item = dict(template)
                item.update({
                    "unit_basis_revision_id": revision,
                    "basis_evidence": {
                        "basis": "one inventory unit represents one item",
                        "source": "user_confirmation",
                        "actor": "synthetic-fixture",
                        "product_revision_id": revision,
                        "confirmed_at": "2026-09-01T12:00:00+00:00",
                    },
                })
                items.append(item)
            if self.include_fixed_bundle:
                items.append({
                    "kind": "fixed_bundle",
                    "packaging_id": "bundle-rojas-mixed",
                    "product_key": key,
                    "name": "Kit mixto de calzas",
                    "components": [
                        {"internal_sku": channel_fixture.SKU_STD, "quantity": 2},
                        {"internal_sku": channel_fixture.SKU_ROJ, "quantity": 1},
                    ],
                    "units_per_sale": 3,
                    "hero_sha256": hashlib.sha256(b"fixture:bundle:hero").hexdigest(),
                    "detail_sha256s": [hashlib.sha256(b"fixture:bundle:detail").hexdigest()],
                    "active": True,
                    "version": 7,
                    "unit_basis_revision_id": revision,
                    "basis_evidence": {
                        "basis": "one inventory unit represents one item",
                        "source": "user_confirmation",
                        "actor": "synthetic-fixture",
                        "product_revision_id": revision,
                        "confirmed_at": "2026-09-01T12:00:00+00:00",
                    },
                    "publish_readiness": {"ready": True, "issues": []},
                })
        return {
            "product_key": key,
            "current_product_revision_id": revision,
            "items": items,
            "unit_basis_blocked_reason": None,
            "unit_basis_confirmation_required": False,
            "base_unit_confirmation_required": False,
            "can_write": context.has_capability(Capability.PRODUCT_WRITE),
        }

    def save(self, *args: Any, **kwargs: Any) -> dict[str, object]:
        raise InvalidStateError("packaging writes are disabled in the channel browser fixture")

    def set_active(self, *args: Any, **kwargs: Any) -> dict[str, object]:
        raise InvalidStateError("packaging writes are disabled in the channel browser fixture")


class SyntheticBoundHeroQuery:
    """包装选中的合成 Hero 为 STD/ROJ 提供可校验的合成 variant bindings。"""

    _VARIANTS = {
        channel_fixture.HERO_ML_1: ("v-calzas-rojas-1", "v-calzas-rojas-2"),
        channel_fixture.HERO_PARIS_1: ("v-calzas-rojas-1", "v-calzas-rojas-2"),
        channel_fixture.HERO_ML_2: ("v-polera-negra-1",),
    }

    def __init__(self, delegate: Any) -> None:
        self._delegate = delegate

    def _with_bindings(self, view: HeroVersionView) -> HeroVersionView:
        variant_ids = self._VARIANTS.get(view.hero_version_id, ())
        bindings = tuple(HeroBindingView(
            variant_id=variant_id,
            sha256=hashlib.sha256(f"synthetic:{view.hero_version_id}:{variant_id}".encode()).hexdigest(),
        ) for variant_id in variant_ids)
        return HeroVersionView(
            hero_version_id=view.hero_version_id,
            product_key=view.product_key,
            version_name=view.version_name,
            status=HeroVersionStatus.READY,
            created_by=view.created_by,
            created_at=view.created_at,
            updated_at=view.updated_at,
            bindings=bindings,
        )

    def list(self, product_key: object, context: ExecutionContext) -> tuple[HeroVersionView, ...]:
        return tuple(self._with_bindings(view) for view in self._delegate.list(product_key, context))

    def get(self, product_key: object, hero_version_id: object, context: ExecutionContext) -> HeroVersionView:
        return self._with_bindings(self._delegate.get(product_key, hero_version_id, context))


class SyntheticBundleMediaResolver:
    """固定组合按冻结的整包 SHA 解析；旧模式继续委托既有 SKU resolver。"""

    def __init__(self, delegate: Any) -> None:
        self._delegate = delegate

    def resolve_media_selection(self, plan: Any) -> Any:
        if not plan.members or plan.members[0].packaging_kind != "fixed_bundle":
            return self._delegate.resolve_media_selection(plan)
        member = plan.members[0]
        if member.internal_sku is not None or not member.sale_identity:
            raise InvalidStateError("fixture fixed bundle must use its sale identity")
        assets = [PlanMediaAssetRef(
            internal_sku=None, sale_key=member.sale_identity,
            media_id=member.hero_sha256, sha256=member.hero_sha256,
            role=MediaRole.HERO, ordinal=0,
        )]
        assets.extend(PlanMediaAssetRef(
            internal_sku=None, sale_key=member.sale_identity,
            media_id=sha, sha256=sha, role=MediaRole.DETAIL, ordinal=index,
        ) for index, sha in enumerate(member.detail_sha256s))
        return build_media_selection(plan=plan, assets=assets)


class SyntheticFixedBundleLabels:
    """确定性合成正式 es-CL SKU 标签，供组合文案预览使用。"""

    def labels(self, product_key: str, revision_id: str, internal_skus: tuple[str, ...]) -> dict[str, str]:
        if product_key != channel_fixture.PRODUCT_ROJAS or revision_id != channel_fixture.REVISION_ROJAS:
            raise InvalidStateError("fixture fixed-bundle labels require the seeded source revision")
        allowed = {
            channel_fixture.SKU_STD: "Calza deportiva negra talla S",
            channel_fixture.SKU_ROJ: "Calza deportiva roja talla M",
        }
        if any(sku not in allowed for sku in internal_skus):
            raise InvalidStateError("fixture fixed-bundle labels do not contain the requested SKU")
        return {sku: allowed[sku] for sku in internal_skus}


def build_fixture(*, port: int = 8897, actor: str = "peter", fixed_bundle: bool = False,
                  read_delay_seconds: float = 0) -> tuple[Any, Any]:
    channel_fixture.validate_fixture_environment()
    composition = channel_fixture.build_fixture_composition()
    packagings = SyntheticPackagingService(include_fixed_bundle=fixed_bundle)
    composition.hero_query = SyntheticBoundHeroQuery(composition.hero_query)

    if fixed_bundle:
        # The read DTO is synthetic, but plan persistence deliberately enforces that
        # every fixed-bundle member references an immutable configuration version.
        # Seed only this synthetic version and its synthetic Gallery facts so the
        # browser/API path exercises the same storage invariant as production.
        bundle = next(item for item in packagings.list(
            channel_fixture.PRODUCT_ROJAS,
            channel_fixture._ctx("bob", idempotency_key="fixture-bundle-read"),
        )["items"] if item.get("kind") == "fixed_bundle")
        database = composition.database
        conn = database.connect()
        try:
            with database.transaction(conn):
                for digest in (bundle["hero_sha256"], *bundle["detail_sha256s"]):
                    conn.execute(
                        "INSERT INTO media_asset_facts VALUES(?,?,?,?,?,?)",
                        (digest, "jpeg", 10, 10, 100, "2026-09-01T12:00:00+00:00"),
                    )
                    conn.execute(
                        "INSERT INTO product_gallery_assets VALUES(?,?,?,?,?)",
                        (channel_fixture.PRODUCT_ROJAS, digest, "synthetic-bundle.jpg", "fixture", "2026-09-01T12:00:00+00:00"),
                    )
                conn.execute(
                    "INSERT INTO fixed_bundle_identities(bundle_id,product_key,kind,current_version,created_at,updated_at) "
                    "VALUES(?,?,'fixed_bundle',0,?,?)",
                    (bundle["packaging_id"], channel_fixture.PRODUCT_ROJAS,
                     "2026-09-01T12:00:00+00:00", "2026-09-01T12:00:00+00:00"),
                )
                conn.execute(
                    "INSERT INTO fixed_bundle_versions(bundle_id,product_key,version,name,components_json,units_per_sale,"
                    "internal_skus_json,hero_sha256,detail_sha256s_json,active,created_at,updated_at,created_by,"
                    "source_revision_id,unit_basis_revision_id,basis_evidence_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (bundle["packaging_id"], channel_fixture.PRODUCT_ROJAS, bundle["version"], bundle["name"],
                     json.dumps(sorted(bundle["components"], key=lambda row: row["internal_sku"]), separators=(",", ":")), bundle["units_per_sale"],
                     json.dumps(sorted({row["internal_sku"] for row in bundle["components"]}), separators=(",", ":")), bundle["hero_sha256"],
                     json.dumps(bundle["detail_sha256s"], separators=(",", ":")), 1,
                     "2026-09-01T12:00:00+00:00", "2026-09-01T12:00:00+00:00", "fixture",
                     channel_fixture.REVISION_ROJAS, channel_fixture.REVISION_ROJAS,
                     json.dumps(bundle["basis_evidence"], sort_keys=True, separators=(",", ":"))),
                )
                conn.execute(
                    "UPDATE fixed_bundle_identities SET current_version=? WHERE bundle_id=?",
                    (bundle["version"], bundle["packaging_id"]),
                )
        finally:
            conn.close()

    # 3037363+ 的真实 ChannelCommandService 从这同一只读合同复核包装 Revision、
    # SKU、Hero 与版本；旧单件 seed 和浏览器写入继续使用真实 command/store。
    if not hasattr(composition.commands, "_sales_packaging"):
        composition.close()
        raise RuntimeError("channel fixture requires the packaging-aware ChannelCommandService")
    composition.commands._sales_packaging = packagings
    if fixed_bundle:
        composition.commands._fixed_bundle_labels = SyntheticFixedBundleLabels()
        # The base channel fixture resolver predates sale_identity and assumes every
        # plan member has a physical SKU. Keep its legacy behavior while resolving
        # fixed-bundle refs from the immutable SHA snapshot stored on the member.
        composition.media_preparation._resolver = SyntheticBundleMediaResolver(composition.media_resolver)

    if not fixed_bundle:
        # 旧 uniform 演示为 3/5 件装写入合成价格；组合模式只演示计划字段手工售价，
        # 不走旧包装标量价格接口。
        for packaging_id, amount in (("pkg-rojas-3", 23990), ("pkg-rojas-5", 37990)):
            composition.commands.set_channel_price(
                channel_fixture._ctx("bob", idempotency_key=f"fixture-price-{packaging_id}"),
                channel_account_key=channel_fixture.ACCOUNT_ML,
                internal_sku=channel_fixture.SKU_STD,
                amount=amount,
                note="合成包装售价，仅用于浏览器验收",
                product_key=channel_fixture.PRODUCT_ROJAS,
                packaging_id=packaging_id,
            )

    app = create_app(
        resolve_user_role=FixedUserAccessResolver(channel_fixture.DEMO_USERS),
        csrf_secret=channel_fixture.FIXTURE_CSRF_SECRET,
        trusted_proxy_hosts={"testserver", "127.0.0.1", "::1"},
        allowed_hosts={
            "127.0.0.1", "::1", "localhost", "testserver",
            f"127.0.0.1:{port}", f"[::1]:{port}", f"localhost:{port}",
        },
        channel_services=composition.channel_bundle(),
        product_catalog=composition.product_catalog,
        media_services=composition.media_bundle(),
        sales_packaging=packagings,
    )
    app = channel_fixture.demo_identity_app(app, actor=actor)
    if read_delay_seconds > 0:
        @app.middleware("http")
        async def delay_account_dependent_reads(request, call_next):
            path = request.url.path
            if path.endswith("/check") or "/publish-context/" in path:
                await asyncio.sleep(read_delay_seconds)
            return await call_next(request)
    return composition, app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=("127.0.0.1", "::1"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8897)
    parser.add_argument("--actor", choices=tuple(channel_fixture.DEMO_USERS), default="peter")
    parser.add_argument("--fixed-bundle", action="store_true", help="加入合成混合固定组合供发布计划预览")
    parser.add_argument("--read-delay-seconds", type=float, default=0,
                        help="仅延迟账号检查和已发布上下文 GET，供首屏异步状态浏览器验收")
    args = parser.parse_args()
    channel_fixture.validate_loopback_host(args.host)
    if args.read_delay_seconds < 0:
        parser.error("--read-delay-seconds 必须大于等于 0")
    composition, app = build_fixture(port=args.port, actor=args.actor, fixed_bundle=args.fixed_bundle,
                                     read_delay_seconds=args.read_delay_seconds)
    atexit.register(composition.close)
    import uvicorn

    print("包装配置列表为合成 read-only fixture；Mercado fake Adapter、Plan/Price Application 与 SQLite 均为测试实现。")
    print("商品、SKU、库存、Hero 与原单件价格由合成 channel fixture 提供；包装选用 Hero 的绑定和 SHA256 为合成数据，无媒体 bytes/上传验证。")
    if args.fixed_bundle:
        print("固定组合模式：2 × CAL-0001-STD + 1 × CAL-0001-ROJ；所有配置、媒体 SHA 和西语标签均为合成数据，不会发送到渠道。")
        print(f"完整保存演示可选合成无尺码表类目 {channel_fixture.CATEGORY_ML_BUNDLE}；服饰类目仍按官方尺码表要求校验。")
    print(f"打开：http://{args.host}:{args.port}/channel/plans/new")
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        composition.close()


if __name__ == "__main__":
    main()
