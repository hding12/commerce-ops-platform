"""S7 商品库修复：商品目录 Web 合成浏览器 fixture（仅供测试 / 真实浏览器验收）。

本模块把 **V2 真实生产链路**装配为可运行的 FastAPI 应用：真实临时数据根
（``tempfile.mkdtemp`` 下的 ``data/`` + ``secrets/``）、真实 ``Runtime``
（SQLite + Files）、真实 ``ProductCatalogQueryService``（活动 Revision 由
``SQLiteProductCatalogRepository`` 依 ``revision_number`` 判定）、真实 Gallery
素材与内容寻址 Blob，以及真实 ``create_app`` 商品目录页面组。**不读取任何正式
数据根、secrets、生产数据、日志或媒体**：全部内容为确定性合成图片与合成西语商品。

与既有 Intake / Media / Inventory 浏览器 fixture 同一纪律：

- Web 层一律使用正式合入的真实代码（``create_app`` 商品目录页面组 + 既有媒体 /
  库存页面与 API Router）；fixture 只负责在**显式临时数据根**里播种合成数据并
  监听回环，不复制任何 Web 路由或 Application 逻辑。
- 身份由 demo 包装在回环 peer 且缺少 ``X-Authenticated-User`` 时注入演示 actor
  （alice=viewer / bob=editor / dana=admin，均为临时数据根内的合成用户）；非回环
  peer 不做任何注入，仍走安全门禁 fail-closed。
- ``allowed_hosts`` 同时含裸回环 hostname（Origin 校验）与 ``host:port``（Host 头
  校验），支持真实浏览器同源访问；不加入 0.0.0.0 / 外部域名 / 通配符。

启动入口（真实浏览器验收）：

.. code-block:: console

    uv run --project commerce-ops python \\
        commerce-ops/tests/support/product_catalog_browser_fixture.py --port 8880

具体点击路径（demo 身份缺省 bob=editor）：

1. ``http://127.0.0.1:8880/products``：商品列表（名称 / 缩略图 / 类型 / 款式与变体
   数量）；空态商品 ``zapatilla-sin-imagen`` 显示“无图”占位。
2. 点击 ``Calzas deportivas rojas`` 卡片或「查看商品」→ ``/products/calzas-rojas``：
   固定身份栏（名称 / 标识 / 状态 / 类型 / 活动 Revision #2）+ 分区导航 + 款式与
   变体表。
3. 点击「管理图片（素材库）」→ ``/products/calzas-rojas/media/gallery``：真实
   Gallery 页面（素材缩略图来自本 fixture 内容寻址 Blob）。
4. 点击「库存与成本」→ ``/products/calzas-rojas/inventory``：真实库存页面壳。
5. 多 Revision 商品 ``buzo-gris``：落地页名称 / Revision 编号来自 **#2**，验证
   活动 Revision 判定与 revision_id 字典序无关。

测试使用（低层，不启动真实网络；全部合成数据）：

.. code-block:: python

    from support.product_catalog_browser_fixture import build_fixture_runtime
    runtime, app = build_fixture_runtime()   # TestClient 可用
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

from PIL import Image
from core.v2 import ItemStatus, MediaRef, Product, Style, Variant, VariantDims

from commerce_ops.application.contracts import (
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    Role,
)
from commerce_ops.application.media.assets import ProductGalleryAsset
from commerce_ops.application.product import (
    SkuAllocationRequest,
    SkuGenerationBasis,
    SkuVariantRequest,
)
from commerce_ops.application.system.users import UserAccount
from commerce_ops.cli import bootstrap as bootstrap
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.sqlite import SQLiteSkuRegistryRepository

__all__ = [
    "FIXTURE_CSRF_SECRET",
    "LOOPBACK_HOSTS",
    "PRODUCT_PATHS",
    "build_fixture_runtime",
    "parse_args",
    "run_fixture_server",
    "seed_fixture_products",
    "validate_fixture_environment",
    "validate_loopback_host",
]

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

#: fixture 只允许监听回环地址（拒绝 0.0.0.0 / localhost / 主机名等；fail-closed）。
LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "::1"})

#: 合成 CSRF 值（仅本 fixture；绝不用于生产）。
FIXTURE_CSRF_SECRET: Final[str] = "product-catalog-browser-fixture-csrf-0123456789"

#: fixture 允许的临时根前缀（环境守卫用；只校验不读写）。
_TEMPORARY_ROOT_PREFIXES: Final[tuple[str, ...]] = (
    "/tmp/",
    "/private/tmp/",
    "/var/folders/",
    "/private/var/folders/",
)

#: 合成用户（临时数据根内；不引用任何真实身份）。
_SYNTHETIC_USERS: Final[tuple[tuple[str, Role], ...]] = (
    ("alice", Role.VIEWER),
    ("bob", Role.EDITOR),
    ("dana", Role.ADMIN),
)

#: 浏览器验收点击路径（docstring 同步维护）。
PRODUCT_PATHS: Final[dict[str, str]] = {
    "list": "/products",
    "detail": "/products/calzas-rojas",
    "media": "/products/calzas-rojas/media/gallery",
    "inventory": "/products/calzas-rojas/inventory",
    "multi_revision": "/products/buzo-gris",
    "no_image": "/products/zapatilla-sin-imagen",
}


# ---------------------------------------------------------------------------
# 环境守卫与回环校验（零 IO）
# ---------------------------------------------------------------------------


def validate_fixture_environment() -> None:
    """环境守卫：数据根环境变量必须**未设置**（本 fixture 自建临时数据根）。

    若进程已带 ``COMMERCE_OPS_DATA_ROOT`` / ``COMMERCE_OPS_SECRETS_ROOT``，说明可能
    处在正式运行态环境；两者都必须未设置，否则 ``ValueError`` fail-closed。错误
    消息不含环境值。本函数只读取环境变量名，不读取其指向的内容。
    """
    for label in ("COMMERCE_OPS_DATA_ROOT", "COMMERCE_OPS_SECRETS_ROOT"):
        if os.environ.get(label) is not None:
            raise ValueError(
                f"{label} must not be set when starting the synthetic catalog fixture"
            )


def validate_loopback_host(host: object) -> str:
    """只接受回环监听地址；其它值 ``ValueError`` fail-closed（绝不绑定公网接口）。"""
    if not isinstance(host, str) or host not in LOOPBACK_HOSTS:
        raise ValueError("catalog fixture may only bind a loopback address")
    return host


def _require_temporary_root(path: str) -> str:
    """确认自建数据根位于允许的临时前缀内（防御误用；只做路径前缀校验）。"""
    resolved = os.path.realpath(path)
    if not resolved.startswith(_TEMPORARY_ROOT_PREFIXES):
        raise ValueError("fixture data root must live under a temporary directory")
    return resolved


# ---------------------------------------------------------------------------
# 确定性合成图片（内容寻址 sha256 = 内容哈希；不读取任何真实媒体）
# ---------------------------------------------------------------------------


def _synthetic_png_bytes(tag: str) -> bytes:
    """生成确定性合成 PNG（900x900；tag 决定颜色与条纹；不读取任何真实媒体）。"""
    digest = hashlib.sha256(tag.encode("utf-8")).digest()
    color = (40 + digest[0] % 180, 40 + digest[1] % 180, 40 + digest[2] % 180)
    accent = (255 - color[0] // 3, 255 - color[1] // 3, 255 - color[2] // 3)
    image = Image.new("RGB", (900, 900), color)
    for offset in range(0, 900, 60):
        image.paste(accent, (offset, 0, min(offset + 30, 900), 900))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class _MediaRegistrar:
    """把合成图片写入临时数据根的 Gallery + 内容寻址 Blob；返回可用 sha。"""

    def __init__(self, runtime: "bootstrap.Runtime") -> None:
        self.runtime = runtime

    def register(self, product_key: str, tag: str) -> str:
        content = _synthetic_png_bytes(tag)
        sha256 = hashlib.sha256(content).hexdigest()
        stored = self.runtime.media_blob_files.put(content)
        assert stored == sha256
        self.runtime.product_gallery.register(
            ProductGalleryAsset(
                product_key=product_key,
                sha256=sha256,
                basename=f"{tag}.png",
                image_format="png",
                width=900,
                height=900,
                byte_size=len(content),
                created_by="fixture",
                created_at=_T0,
            )
        )
        return sha256


# ---------------------------------------------------------------------------
# 合成商品与 Revision 播种（真实 Runtime；stage/promote + journal + 元数据）
# ---------------------------------------------------------------------------


def _seed_revision(
    runtime: "bootstrap.Runtime",
    product: Product,
    *,
    revision_id: str,
    revision_number: int,
    parent_revision_id: str | None = None,
) -> RevisionMetadata:
    """写入一条权威 Revision（真实文件 stage/promote + journal + 元数据）。"""
    from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
    from commerce_ops.infrastructure.sqlite.repositories import (
        SQLiteMutationJournalRepository,
    )

    adapter = ProductCoreRevisionAdapter(runtime.revision_files)
    snapshot = adapter.make_snapshot(product, revision_id)
    adapter.promote(adapter.stage(snapshot))
    journal = SQLiteMutationJournalRepository(runtime.database)
    mutation_id = f"fixture-{product.product_key}-{revision_id}"
    journal.create(
        MutationJournalRecord(
            mutation_id=mutation_id,
            operation="product.apply",
            status=MutationStatus.PENDING,
            created_at=_T0,
            updated_at=_T0,
        )
    )
    journal.mark_completed(mutation_id, completed_at=_T0)
    metadata = RevisionMetadata(
        revision_id=revision_id,
        product_key=product.product_key,
        revision_number=revision_number,
        parent_revision_id=parent_revision_id,
        product_sha256=snapshot.product_sha256,
        media_manifest_sha256=snapshot.media_manifest_sha256,
        mutation_id=mutation_id,
        changed_by="fixture",
        change_reason="synthetic catalog fixture revision",
        restored_from_revision_id=None,
        created_at=_T0,
    )
    runtime.revision_metadata_repository.create(metadata)
    return metadata


_DIMENSION_CODES: Final[dict[str, str]] = {
    "azul": "AZU",
    "gris": "GRI",
    "negro": "NEG",
    "rojo": "ROJ",
    "s": "S",
    "m": "M",
    "l": "L",
    "42": "42",
}


def _seed_sku_allocation(
    runtime: "bootstrap.Runtime",
    *,
    product_key: str,
    revision_id: str,
    category_code: str,
) -> None:
    """为活动 Revision 的全部活动 Variant 分配合成 SKU。

    真实库存工作区以 SKU Registry 为商品可用性的入口；只播种 Revision 会让库存
    页面稳定返回 404。这里复用正式 SQLite Registry 与开户 trigger，在临时数据根
    中补齐最小合成分配，不伪造库存 API 或页面行为。
    """
    from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter

    product = ProductCoreRevisionAdapter(runtime.revision_files).get(
        product_key, revision_id
    )
    assert product is not None
    variants: list[SkuVariantRequest] = []
    for style in product.styles:
        if style.status != ItemStatus.ACTIVE:
            continue
        # 当前 fixture 的全部活动商品都使用单一 DEFAULT 款式；命名款式需提供经
        # Product Type 确认的 style_code，不在本合成目录验收范围内。
        assert style.style_key == "DEFAULT"
        for variant in style.variants:
            if variant.status != ItemStatus.ACTIVE:
                continue
            color = variant.dimensions.color
            size = variant.dimensions.size
            variants.append(
                SkuVariantRequest(
                    variant_id=variant.variant_id,
                    variant_key=variant.variant_key,
                    basis=SkuGenerationBasis(
                        style_key="default",
                        color=color,
                        color_code=_DIMENSION_CODES[color] if color is not None else None,
                        size=size,
                        size_code=_DIMENSION_CODES[size] if size is not None else None,
                    ),
                    variant_legacy_key=variant.legacy_key,
                )
            )
    SQLiteSkuRegistryRepository(
        runtime.database,
        clock=lambda: _T0,
        write_guard=lambda: None,
    ).allocate_batch(
        SkuAllocationRequest(
            product_id=product.product_id,
            product_key=product.product_key,
            product_type_key=product.product_type_key,
            category_code=category_code,
            variants=tuple(variants),
            product_legacy_key=product.legacy_key,
        )
    )


def seed_fixture_products(runtime: "bootstrap.Runtime") -> None:
    """播种合成商品（全部写入显式临时数据根；不含任何真实数据）。"""
    media = _MediaRegistrar(runtime)

    # 1) 主示例：单 DEFAULT 款式 + 三个活动变体，每个变体两张详情图。
    calzas_keys = ("rojo-s", "rojo-m", "negro-m")
    calzas_variants = []
    for index, variant_key in enumerate(calzas_keys):
        color, size = variant_key.rsplit("-", 1)
        refs = tuple(
            MediaRef(
                sha256=media.register("calzas-rojas", f"calzas-{variant_key}-{n:02d}"),
                filename=f"calzas-{variant_key}-{n:02d}.png",
            )
            for n in (1, 2)
        )
        calzas_variants.append(
            Variant(
                f"v-calzas-{index}",
                variant_key.upper(),
                dimensions=VariantDims(color=color, size=size),
                detail_media_refs=refs,
            )
        )
    _seed_revision(
        runtime,
        Product(
            product_id="p-calzas-rojas",
            product_key="calzas-rojas",
            name="Calza roja (borrador)",
            product_type_key="calzado-deportivo",
            adapter_version="1.0",
            styles=[
                Style(
                    "style-calzas",
                    "DEFAULT",
                    name="Calza base",
                    variants=[calzas_variants[0]],
                )
            ],
        ),
        revision_id="rev-calzas-1",
        revision_number=1,
    )
    # 活动修订（#2）：目录必须选 #2，名称与缩略图都不得回退到 #1。
    _seed_revision(
        runtime,
        Product(
            product_id="p-calzas-rojas",
            product_key="calzas-rojas",
            name="Calzas deportivas rojas",
            product_type_key="calzado-deportivo",
            adapter_version="1.0",
            styles=[
                Style("style-calzas", "DEFAULT", name="Calza base", variants=calzas_variants)
            ],
        ),
        revision_id="rev-calzas-2",
        revision_number=2,
        parent_revision_id="rev-calzas-1",
    )

    # 2) 无图片商品：列表显示中性占位（不放死链接 / 不显示破损图）。
    _seed_revision(
        runtime,
        Product(
            product_id="p-zapatilla",
            product_key="zapatilla-sin-imagen",
            name="Zapatilla sin imágenes",
            product_type_key="calzado-deportivo",
            adapter_version="1.0",
            styles=[
                Style(
                    "style-zapatilla",
                    "DEFAULT",
                    name="Zapatilla base",
                    variants=[
                        Variant(
                            "v-zapatilla-0",
                            "NEGRO-42",
                            dimensions=VariantDims(color="negro", size="42"),
                        )
                    ],
                )
            ],
        ),
        revision_id="rev-zapatilla-1",
        revision_number=1,
    )

    # 3) 多 Revision 商品：revision_id 字典序与序号相反（#2 "rev-buzo-a"）。
    buzo_variants = [
        Variant(
            f"v-buzo-{index}",
            variant_key,
            dimensions=VariantDims(color=color, size=size),
            detail_media_refs=(
                MediaRef(
                    sha256=media.register("buzo-gris", f"buzo-{variant_key}"),
                    filename=f"buzo-{variant_key}.png",
                ),
            ),
        )
        for index, (variant_key, color, size) in enumerate(
            (("GRIS-M", "gris", "m"), ("GRIS-L", "gris", "l"))
        )
    ]
    _seed_revision(
        runtime,
        Product(
            product_id="p-buzo-gris",
            product_key="buzo-gris",
            name="Buzo gris (borrador viejo)",
            product_type_key="polera",
            adapter_version="1.0",
            styles=[
                Style(
                    "style-buzo",
                    "DEFAULT",
                    name="Buzo base",
                    variants=[
                        Variant(
                            "v-buzo-0",
                            "GRIS-M",
                            dimensions=VariantDims(color="gris", size="m"),
                        )
                    ],
                )
            ],
        ),
        revision_id="rev-buzo-z",
        revision_number=1,
    )
    _seed_revision(
        runtime,
        Product(
            product_id="p-buzo-gris",
            product_key="buzo-gris",
            name="Buzo gris con capucha",
            product_type_key="polera",
            adapter_version="1.0",
            styles=[Style("style-buzo", "DEFAULT", name="Buzo base", variants=buzo_variants)],
        ),
        revision_id="rev-buzo-a",
        revision_number=2,
        parent_revision_id="rev-buzo-z",
    )

    # 4) 归档款式示例：验证活动变体计数只统计活动款式内的活动变体。
    _seed_revision(
        runtime,
        Product(
            product_id="p-polera-azul",
            product_key="polera-azul",
            name="Polera de algodón azul",
            product_type_key="polera",
            adapter_version="1.0",
            styles=[
                Style(
                    "style-polera",
                    "DEFAULT",
                    name="Polera base",
                    variants=[
                        Variant(
                            "v-polera-0",
                            "AZUL-S",
                            dimensions=VariantDims(color="azul", size="s"),
                            detail_media_refs=(
                                MediaRef(
                                    sha256=media.register("polera-azul", "polera-azul-s"),
                                    filename="polera-azul-s.png",
                                ),
                            ),
                        )
                    ],
                ),
                Style(
                    "style-polera-archivada",
                    "archivada",
                    name="Línea archivada",
                    status=ItemStatus.ARCHIVED,
                    variants=[
                        Variant(
                            "v-polera-1",
                            "VERDE-M",
                            status=ItemStatus.ARCHIVED,
                            dimensions=VariantDims(color="verde", size="m"),
                        )
                    ],
                ),
            ],
        ),
        revision_id="rev-polera-1",
        revision_number=1,
    )

    # 真实库存组合要求 Product 已有权威 SKU 分配；分配后 migration 11 trigger
    # 同时为每个 SKU 建立 0 余额开户，使浏览器能完整打开库存工作区。
    for product_key, revision_id, category_code in (
        ("calzas-rojas", "rev-calzas-2", "CAL"),
        ("zapatilla-sin-imagen", "rev-zapatilla-1", "CAL"),
        ("buzo-gris", "rev-buzo-a", "POL"),
        ("polera-azul", "rev-polera-1", "POL"),
    ):
        _seed_sku_allocation(
            runtime,
            product_key=product_key,
            revision_id=revision_id,
            category_code=category_code,
        )


# ---------------------------------------------------------------------------
# 装配与运行
# ---------------------------------------------------------------------------


def _demo_identity_app(app: Any, *, actor: str) -> Any:
    """合成演示包装：回环 peer 且缺少身份头时注入演示 actor（非回环不做注入）。"""

    async def wrapper(scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope.get("type") == "http" and scope.get("method") in (
            "GET",
            "POST",
            "PUT",
            "DELETE",
            "PATCH",
        ):
            client = scope.get("client")
            peer_host = client[0] if client else None
            if peer_host in ("127.0.0.1", "::1"):
                headers = scope.setdefault("headers", [])
                lowered = [key.lower() for key, _ in headers]
                if b"x-authenticated-user" not in lowered:
                    headers.append((b"x-authenticated-user", actor.encode("utf-8")))
        await app(scope, receive, send)

    return wrapper


def build_fixture_runtime(
    *,
    port: int = 8880,
    actor: str = "bob",
    demo_identity: bool = False,
    data_root: str | None = None,
) -> tuple["bootstrap.Runtime", Any]:
    """构造临时数据根 + 真实 Runtime + 真实 ``create_app``（返回 runtime 与 app）。

    全部状态位于临时数据根（缺省 ``tempfile.mkdtemp``；测试可显式传入
    ``tmp_path`` 派生根以避免遗留目录）；构造后调用方可直接用 ``TestClient(app)``
    做低层验证，或由 ``run_fixture_server`` 启动真实浏览器验收。
    """
    validate_fixture_environment()
    if data_root is None:
        root = tempfile.mkdtemp(prefix="commerce-ops-catalog-fixture-")
    else:
        root = data_root
        os.makedirs(root, exist_ok=True)
    _require_temporary_root(root)
    config = RuntimeConfig(
        data_root=str(Path(root) / "data"),
        secrets_root=str(Path(root) / "secrets"),
    )
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    for username, role in _SYNTHETIC_USERS:
        runtime.user_repository.add(
            UserAccount(
                username=username,
                role=role,
                enabled=True,
                created_at=_T0,
                created_by="fixture",
                updated_at=_T0,
                updated_by="fixture",
            )
        )
    seed_fixture_products(runtime)

    from commerce_ops.web import create_app

    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=FIXTURE_CSRF_SECRET,
        allowed_hosts={
            # 裸回环 hostname：供 Origin hostname 校验（含 IPv6 ``::1``）。
            "127.0.0.1",
            "::1",
            "localhost",
            # Host 头精确项（含端口）：浏览器经回环访问。
            f"127.0.0.1:{port}",
            f"[::1]:{port}",
            f"localhost:{port}",
            # TestClient（ASGI 进程内）默认 Host。
            "testserver",
        },
        trusted_proxy_hosts={"testclient", "127.0.0.1", "::1"},
    )
    app = create_app(**deps.to_create_app_kwargs())
    if demo_identity:
        app = _demo_identity_app(app, actor=actor)
    return runtime, app


def run_fixture_server(
    *, host: str = "127.0.0.1", port: int = 8880, actor: str = "bob"
) -> None:
    """启动商品目录合成 Web 服务（仅回环；供真实浏览器验收）。"""
    host = validate_loopback_host(host)
    runtime, app = build_fixture_runtime(port=port, actor=actor, demo_identity=True)
    import uvicorn

    print("商品目录合成 fixture 已就绪（合成数据；不读取任何正式运行态）。")  # noqa: T201
    print(f"演示身份：{actor}；数据根：临时目录（进程结束后可删除）。")  # noqa: T201
    print(f"打开 http://{host}:{port}{PRODUCT_PATHS['list']}")  # noqa: T201
    for label, path in PRODUCT_PATHS.items():
        print(f"  - {label}: {path}")  # noqa: T201
    print("  单商品 URL 编码示例：" f"/products/{quote('calzas-rojas', safe='')}")  # noqa: T201
    del runtime  # 仅保留 app；runtime 由 app 闭包持引
    uvicorn.run(app, host=host, port=port, log_level="info")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="S7 商品库修复 · 商品目录 Web 合成 fixture（临时数据根；仅监听回环）"
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        choices=sorted(LOOPBACK_HOSTS),
        help="监听地址：仅允许回环 127.0.0.1 或 ::1（缺省 127.0.0.1）",
    )
    parser.add_argument("--port", type=int, default=8880)
    parser.add_argument(
        "--actor",
        default="bob",
        help="演示身份（alice=viewer / bob=editor / dana=admin）",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    import sys

    _src = Path(__file__).resolve().parents[2] / "src"
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
    _args = parse_args()
    run_fixture_server(host=_args.host, port=_args.port, actor=_args.actor)
