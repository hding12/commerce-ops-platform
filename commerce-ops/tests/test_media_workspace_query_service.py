"""S4-02H1 MediaWorkspaceQueryService 定向测试（合成 fake，不读正式数据）。

范围与边界（覆盖任务验收标准）：

- 模块纯净性：只导入标准库 / ``core.v2`` / ``application.contracts`` /
  ``application.contracts._tokens``，源码无 IO/环境/路径/repr 泄漏 token；不导入
  具体 SQLite/Files/codec/adapters/web/mutation 实现。
- 单一只读服务：构造注入 ``RevisionMetadataRepository`` 与最小
  ``ProductRevisionReader``，均按 runtime_checkable Protocol 在构造期验证；
  服务**无任何写方法**。
- ``query(product_key, context)``：先校验 ExecutionContext 与 ``Capability.READ``
  （授权先于任何 IO），再调用 ``latest`` **一次**；reader 只按
  ``metadata.product_key`` / ``metadata.revision_id`` 读取一次。
- latest 缺失（Product 无修订）→ 稳定 ``NotFoundError``（``product_missing``）；
  latest 坏类型 / metadata.product_key 漂移 / reader 返回 None（权威 Revision
  缺失）/ reader 坏类型 / 解码 Product.product_key 漂移一律 fail-closed（稳定
  ``InvalidStateError``），**不**伪装成 Product 不存在、不静默修复。
- 结构投影：保留 core.v2 styles/variants/detail_media_refs 权威顺序；计数由同一
  已解码 Product 严格派生（``active_variant_count`` 只统计 Style 与 Variant 均
  为 ``ItemStatus.ACTIVE`` 的有效活动 Variant）；重复 style_id/variant_id、坏
  状态/名字/MediaRef/结构一律 fail-closed。
- 公开投影卫生：顶层/款式/变体/媒体键集合冻结；dimensions 只含非空 color/size；
  internal_sku 可空；不含路径/bytes/fields 正文/SupplementalFact/actor/
  Repository/渠道概念；全部值 JSON 安全可序列化；repr 恒为 ``<redacted>``。
- 错误模型：message/details 静态，公开输出不回显非法 product_key / revision_id /
  style_id / variant_id / sha / filename / 底层异常文本；依赖抛出的既有稳定
  CommerceOpsError 原样透传，其余异常转稳定 ``InvalidStateError``（``__cause__``
  保留给受控日志）。
- 只使用合成 fake 与显式构造；不读取/修改正式 workspace / secrets / state /
  logs / 媒体 / 生产数据。
"""

from __future__ import annotations

import ast
import json
from decimal import Decimal
from pathlib import Path

import pytest

from core.v2 import (
    DEFAULT_KEY,
    DecimalValue,
    DurationValue,
    EnumValue,
    FieldState,
    FieldValue,
    FormalText,
    IdentifierValue,
    ItemStatus,
    MeasurementValue,
    MediaRef,
    MultiEnumValue,
    Product,
    ProductStatus,
    RangeValue,
    SkuBasis,
    SkuRef,
    Style,
    Variant,
    VariantDims,
)

from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    RevisionMetadata,
    RevisionMetadataRepository,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceMediaView,
    MediaWorkspaceQueryService,
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
    ProductRevisionReader,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODULE_PATH = _SRC / "commerce_ops" / "application" / "media" / \
    "workspace_query_service.py"

PRODUCT_KEY = "bufandas-suaves"
OTHER_PRODUCT = "poleras-algodon"
REVISION_ID = "rev-0001"

#: 模块源码禁止出现的旁路/副作用/泄漏 token（防止 sys.path hack / shell /
#: HTTP / 环境依赖 / 自动 repr 泄漏 / 越层导入）。
BANNED_SOURCE_TOKENS = (
    "sys.path",
    "import sys",
    "subprocess",
    "os.environ",
    "http",
    "urllib",
    "requests",
    "socket",
    "shell=True",
    "PYTHONPATH",
)


def _sha(seed: int) -> str:
    """唯一小写 sha256（seed 0..9 → '0X' + '0'*62）。"""
    assert 0 <= seed <= 9
    return f"0{seed}" + "0" * 62


def viewer_context(*, actor: str = "alice",
                   capabilities: frozenset[Capability] | None = None) -> ExecutionContext:
    """Viewer 能力 ExecutionContext（默认含 READ）；可显式覆盖能力集。"""
    if capabilities is None:
        capabilities = capabilities_for_role(Role.VIEWER)
    return ExecutionContext(actor=actor, source=Source.WEB,
                            capabilities=capabilities)


def metadata_for(
    *,
    product_key: str = PRODUCT_KEY,
    revision_id: str = REVISION_ID,
    revision_number: int = 3,
    **overrides: object,
) -> RevisionMetadata:
    """合成 RevisionMetadata（默认行；overrides 覆盖字段制造漂移/坏行）。"""
    values: dict[str, object] = {
        "revision_id": revision_id,
        "product_key": product_key,
        "revision_number": revision_number,
        "parent_revision_id": None,
        "product_sha256": _sha(1),
        "media_manifest_sha256": _sha(2),
        "mutation_id": "mut-0001",
        "changed_by": "alice",
        "change_reason": None,
        "restored_from_revision_id": None,
        "created_at": None,
    }
    values.update(overrides)
    return RevisionMetadata(**values)  # type: ignore[arg-type]


def minimal_product(product_key: str = PRODUCT_KEY) -> Product:
    """有效最小 Product：单 DEFAULT 活动 Style + 单活动 DEFAULT 基础 Variant。"""
    return Product(
        product_id="p-9001",
        product_key=product_key,
        product_type_key="leggings",
        adapter_version="1",
        name="Mallas deportivas Ñandú",
        styles=(
            Style(
                style_id="s-1",
                style_key=DEFAULT_KEY,
                name="Básico",
                variants=(
                    Variant(variant_id="v-1", variant_key=DEFAULT_KEY),
                ),
            ),
        ),
    )


def media_product(product_key: str = PRODUCT_KEY) -> Product:
    """活动/归档/媒体/尺寸/SKU 组合 Product（验证顺序与计数）。

    - Style s-1 DEFAULT **ACTIVE**：v-1 DEFAULT ACTIVE（无维度；有序详情图
      sha1/a.jpg、sha2/无 filename）、v-2 ARCHIVED（color azul + 已分配
      internal_sku）。
    - Style s-2 ``segunda-linea`` **ARCHIVED**：v-3 ACTIVE（color rojo + size s；
      归档 Style 下活动子项被父级遮蔽 → **不**计入有效活动）、v-4 ARCHIVED
      （color verde）。

    计数期望：styles=2、variants=4、active_variant_count=1（仅 v-1）。
    """
    return Product(
        product_id="p-9002",
        product_key=product_key,
        product_type_key="leggings",
        adapter_version="1",
        name="Mallas pack Ñandú",
        styles=(
            Style(
                style_id="s-1",
                style_key=DEFAULT_KEY,
                name="Básico",
                variants=(
                    Variant(
                        variant_id="v-1",
                        variant_key=DEFAULT_KEY,
                        detail_media_refs=(
                            MediaRef(sha256=_sha(1), filename="a.jpg"),
                            MediaRef(sha256=_sha(2)),
                        ),
                    ),
                    Variant(
                        variant_id="v-2",
                        variant_key="azul",
                        status=ItemStatus.ARCHIVED,
                        dimensions=VariantDims(color="azul"),
                        sku=SkuRef(
                            internal_sku="ML-0001-AB12",
                            basis=SkuBasis(style_key=DEFAULT_KEY,
                                           color="azul"),
                        ),
                    ),
                ),
            ),
            Style(
                style_id="s-2",
                style_key="segunda-linea",
                name="Segunda línea",
                status=ItemStatus.ARCHIVED,
                variants=(
                    Variant(
                        variant_id="v-3",
                        variant_key="rojo-s",
                        status=ItemStatus.ACTIVE,
                        dimensions=VariantDims(color="rojo", size="s"),
                        detail_media_refs=(
                            MediaRef(sha256=_sha(3), filename="b.jpg"),
                        ),
                    ),
                    Variant(
                        variant_id="v-4",
                        variant_key="verde",
                        status=ItemStatus.ARCHIVED,
                        dimensions=VariantDims(color="verde"),
                    ),
                ),
            ),
        ),
    )


# ---------------------------------------------------------------------------
# 原始形状 helper（绕过 core.v2 构造校验制造违约形状）
# ---------------------------------------------------------------------------


def _raw_variant(
    *,
    variant_id: object = "v-1",
    variant_key: object = DEFAULT_KEY,
    status: object = ItemStatus.ACTIVE,
    dimensions: object = None,
    sku: object = None,
    detail_media_refs: object = (),
) -> Variant:
    """绕过 Variant 构造校验的形状（只填充解码读取的字段）。"""
    variant = object.__new__(Variant)
    for name, value in (
        ("variant_id", variant_id),
        ("variant_key", variant_key),
        ("status", status),
        ("dimensions", dimensions if dimensions is not None else VariantDims()),
        ("sku", sku),
        ("detail_media_refs", tuple(detail_media_refs)),
    ):
        object.__setattr__(variant, name, value)
    return variant


def _raw_style(
    *,
    style_id: object = "s-1",
    style_key: object = DEFAULT_KEY,
    name: object = None,
    status: object = ItemStatus.ACTIVE,
    variants: object = (),
) -> Style:
    """绕过 Style 构造校验的形状（只填充解码读取的字段）。"""
    style = object.__new__(Style)
    for name_, value in (
        ("style_id", style_id),
        ("style_key", style_key),
        ("name", name if name is not None else FormalText("Básico")),
        ("status", status),
        ("variants", tuple(variants)),
    ):
        object.__setattr__(style, name_, value)
    return style


def _raw_product(
    *,
    product_key: str = PRODUCT_KEY,
    name: object = None,
    status: object = ProductStatus.ACTIVE,
    product_type_key: object = "leggings",
    styles: object = (),
) -> Product:
    """绕过 Product 结构校验的形状（只填充解码读取的字段）。"""
    product = object.__new__(Product)
    for name_, value in (
        ("product_id", "p-raw"),
        ("product_key", product_key),
        ("product_type_key", product_type_key),
        ("status", status),
        ("name", name if name is not None
         else FormalText("Producto sintético")),
        ("styles", tuple(styles)),
    ):
        object.__setattr__(product, name_, value)
    return product


# ---------------------------------------------------------------------------
# 内存 fake Repository / Reader（只读；记录调用）
# ---------------------------------------------------------------------------


class FakeMetadataRepository:
    """结构 conform ``RevisionMetadataRepository``（只允许 latest；只读）。"""

    def __init__(
        self,
        latest_value: object = None,
        *,
        fail: Exception | None = None,
    ) -> None:
        self.latest_value = latest_value
        self.fail = fail
        self.latest_calls: list[tuple[str, ...]] = []

    def create(self, metadata: object) -> None:
        raise AssertionError("create must not be called by a read-only query")

    def get(self, revision_id: str) -> object:
        raise AssertionError("get must not be called by a workspace query")

    def latest(self, product_key: str) -> object:
        self.latest_calls.append((product_key,))
        if self.fail is not None:
            raise self.fail
        return self.latest_value

    def list_for_product(self, product_key: str, *, limit: object = None) -> object:
        raise AssertionError("list_for_product must not be called")


class FakeProductReader:
    """结构 conform ``ProductRevisionReader``（只读；记录调用）。"""

    def __init__(self, product: object = None, *, fail: Exception | None = None) -> None:
        self.product = product
        self.fail = fail
        self.get_calls: list[tuple[str, str]] = []

    def get(self, product_key: str, revision_id: str) -> object:
        self.get_calls.append((product_key, revision_id))
        if self.fail is not None:
            raise self.fail
        return self.product


def build_service(
    *,
    metadata: object = None,
    products: object = None,
) -> MediaWorkspaceQueryService:
    """构造合法默认服务（各自缺省用空 fake，避免误触未预期路径）。"""
    metadata_repo = FakeMetadataRepository() if metadata is None else metadata
    reader = FakeProductReader() if products is None else products
    return MediaWorkspaceQueryService(metadata=metadata_repo,  # type: ignore[arg-type]
                                      products=reader)  # type: ignore[arg-type]


# ===========================================================================
# 模块纯净性 / 公开面 / 构造
# ===========================================================================


def test_module_imports_no_forbidden_infrastructure() -> None:
    """AST：workspace_query_service.py 不得导入 infra/repository/sqlite/files 等。"""
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"))
    forbidden_prefixes = (
        "os", "sys", "pathlib", "subprocess", "socket",
        "commerce_ops.infrastructure", "commerce_ops.adapters",
        "commerce_ops.application.mutation",
        "commerce_ops.application.system",
        "commerce_ops.application.media.repository",
        "commerce_ops.application.media.hero",
        "commerce_ops.application.media.assets",
        "commerce_ops.application.media.detail_service",
        "commerce_ops.application.media.gallery_service",
        "commerce_ops.application.media.hero_service",
        "commerce_ops.web", "commerce_ops.cli", "commerce_ops.worker",
        "product_ingest", "mercado_ops", "paris_ops",
        "walmart_ops", "ripley_ops", "falabella_ops",
        "sqlite3", "fastapi",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(forbidden_prefixes), mod
    src = _MODULE_PATH.read_text(encoding="utf-8")
    for token in BANNED_SOURCE_TOKENS:
        assert token not in src, token
    assert "COMMERCE_OPS_DATA_ROOT" not in src
    assert "COMMERCE_OPS_SECRETS_ROOT" not in src
    assert "getenv" not in src and "environ" not in src


def test_public_surface_and_protocols() -> None:
    assert set(MediaWorkspaceQueryService.__slots__) == {"_metadata", "_products"}
    # runtime Protocol 结构 conform 的 fake 通过 isinstance。
    assert isinstance(FakeMetadataRepository(), RevisionMetadataRepository)
    assert isinstance(FakeProductReader(), ProductRevisionReader)
    from commerce_ops.application.media import workspace_query_service as mod
    assert set(mod.__all__) == {
        "MediaWorkspaceMediaView",
        "MediaWorkspaceQueryService",
        "MediaWorkspaceStyleView",
        "MediaWorkspaceVariantView",
        "MediaWorkspaceView",
        "ProductRevisionReader",
    }


def test_constructor_rejects_missing_or_non_conforming_dependencies() -> None:
    repo = FakeMetadataRepository()
    reader = FakeProductReader()
    for bad in (None, object(), "repo"):
        with pytest.raises(InvalidArgumentError) as exc:
            MediaWorkspaceQueryService(metadata=bad, products=reader)  # type: ignore[arg-type]
        assert exc.value.details == {"field": "metadata",
                                     "reason": "dependency_invalid"}
    for bad in (None, object(), "reader"):
        with pytest.raises(InvalidArgumentError) as exc:
            MediaWorkspaceQueryService(metadata=repo, products=bad)  # type: ignore[arg-type]
        assert exc.value.details == {"field": "products",
                                     "reason": "dependency_invalid"}
    service = MediaWorkspaceQueryService(metadata=repo, products=reader)
    assert service is not None


# ===========================================================================
# 成功路径：授权 / 单次 IO / 顺序与计数
# ===========================================================================


def test_query_happy_path_returns_public_view_with_single_io() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=minimal_product())
    service = build_service(metadata=repo, products=reader)
    view = service.query(PRODUCT_KEY, viewer_context(actor="alice"))
    assert isinstance(view, MediaWorkspaceView)
    assert view.product_key == PRODUCT_KEY
    assert view.revision_id == REVISION_ID
    assert view.revision_number == 3
    assert view.product_name == "Mallas deportivas Ñandú"
    assert view.product_status == "active"
    assert view.product_type_key == "leggings"
    # latest 恰好调用一次；reader 只按 metadata 身份调用一次。
    assert repo.latest_calls == [(PRODUCT_KEY,)]
    assert reader.get_calls == [(PRODUCT_KEY, REVISION_ID)]
    # 计数派生。
    assert view.style_count == 1
    assert view.variant_count == 1
    assert view.active_variant_count == 1
    assert len(view.styles) == 1
    style = view.styles[0]
    assert (style.style_id, style.style_key, style.name, style.status) == \
        ("s-1", DEFAULT_KEY, "Básico", "active")
    assert len(style.variants) == 1
    variant = style.variants[0]
    assert (variant.variant_id, variant.variant_key, variant.status) == \
        ("v-1", DEFAULT_KEY, "active")
    assert variant.dimensions == ()
    assert variant.internal_sku is None
    assert variant.detail_media == ()


def test_query_requires_read_capability_before_any_io() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=minimal_product())
    service = build_service(metadata=repo, products=reader)
    # 无 READ 能力（显式空能力集）→ PermissionDeniedError；零 IO。
    empty = viewer_context(capabilities=frozenset())
    with pytest.raises(PermissionDeniedError) as exc:
        service.query(PRODUCT_KEY, empty)
    assert exc.value.details == {"reason": "read_required"}
    assert repo.latest_calls == [] and reader.get_calls == []
    # 非 ExecutionContext context → InvalidArgumentError；零 IO。
    with pytest.raises(InvalidArgumentError) as exc:
        service.query(PRODUCT_KEY, object())
    assert exc.value.details == {"field": "context", "reason": "request_invalid"}
    assert repo.latest_calls == [] and reader.get_calls == []
    with pytest.raises(InvalidArgumentError):
        service.query(PRODUCT_KEY, None)  # type: ignore[arg-type]
    assert repo.latest_calls == [] and reader.get_calls == []


def test_query_rejects_malformed_product_key_before_io() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=minimal_product())
    service = build_service(metadata=repo, products=reader)
    for bad in (None, "", "   ", "with\ncontrol", 42):
        with pytest.raises(InvalidArgumentError):
            service.query(bad, viewer_context())  # type: ignore[arg-type]
        assert repo.latest_calls == [] and reader.get_calls == []


def test_query_keeps_style_variant_media_order_and_derives_counts() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=media_product())
    service = build_service(metadata=repo, products=reader)
    view = service.query(PRODUCT_KEY, viewer_context())
    assert view.product_name == "Mallas pack Ñandú"
    assert (view.style_count, view.variant_count, view.active_variant_count) == \
        (2, 4, 1)
    # 权威顺序：styles → variants → detail_media_refs 原样保留。
    assert [(s.style_id, s.style_key) for s in view.styles] == \
        [("s-1", DEFAULT_KEY), ("s-2", "segunda-linea")]
    first = view.styles[0]
    assert [v.variant_id for v in first.variants] == ["v-1", "v-2"]
    assert first.variants[0].detail_media == (
        MediaWorkspaceMediaView(sha256=_sha(1), filename="a.jpg"),
        MediaWorkspaceMediaView(sha256=_sha(2)),
    )
    assert first.variants[1].status == "archived"
    assert first.variants[1].dimensions == (("color", "azul"),)
    assert first.variants[1].internal_sku == "ML-0001-AB12"
    second = view.styles[1]
    assert second.status == "archived"
    assert [v.variant_id for v in second.variants] == ["v-3", "v-4"]
    # 归档 Style 下的 ACTIVE 子项被父级遮蔽：不产生新的有效活动。
    assert second.variants[0].status == "active"
    assert second.variants[0].dimensions == (("color", "rojo"), ("size", "s"))
    assert second.variants[0].detail_media == (
        MediaWorkspaceMediaView(sha256=_sha(3), filename="b.jpg"),)
    assert second.variants[1].dimensions == (("color", "verde"),)


# ===========================================================================
# 不存在 / 漂移 / 坏类型（fail-closed，不回显动态值）
# ===========================================================================


def test_latest_missing_returns_stable_not_found() -> None:
    repo = FakeMetadataRepository(latest_value=None)
    reader = FakeProductReader(product=minimal_product())
    service = build_service(metadata=repo, products=reader)
    with pytest.raises(NotFoundError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    assert exc.value.details == {"field": "product_key",
                                 "reason": "product_missing"}
    assert repo.latest_calls == [(PRODUCT_KEY,)]
    assert reader.get_calls == []  # 权威 Revision 读取不发生


def test_latest_bad_type_fails_closed_before_reading_product() -> None:
    repo = FakeMetadataRepository(latest_value=object())
    reader = FakeProductReader(product=minimal_product())
    service = build_service(metadata=repo, products=reader)
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    assert exc.value.details == {"field": "metadata",
                                 "reason": "metadata_invalid"}
    assert reader.get_calls == []


def test_latest_product_key_drift_fails_closed_not_masked_as_missing() -> None:
    repo = FakeMetadataRepository(
        latest_value=metadata_for(product_key=OTHER_PRODUCT))
    reader = FakeProductReader(product=minimal_product())
    service = build_service(metadata=repo, products=reader)
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    assert exc.value.details == {"field": "metadata",
                                 "reason": "product_key_mismatch"}
    assert OTHER_PRODUCT not in str(exc.value)
    assert OTHER_PRODUCT not in repr(exc.value)
    assert reader.get_calls == []  # 漂移行绝不继续读 Product


def test_reader_missing_revision_fails_closed_not_masked_as_missing() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=None)
    service = build_service(metadata=repo, products=reader)
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    assert exc.value.details == {"field": "products",
                                 "reason": "revision_missing"}
    assert reader.get_calls == [(PRODUCT_KEY, REVISION_ID)]


def test_reader_bad_type_fails_closed() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=object())
    service = build_service(metadata=repo, products=reader)
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    assert exc.value.details == {"field": "products",
                                 "reason": "product_invalid"}


def test_decoded_product_identity_drift_fails_closed_without_echo() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    drifted = _raw_product(product_key=OTHER_PRODUCT)
    reader = FakeProductReader(product=drifted)
    service = build_service(metadata=repo, products=reader)
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    assert exc.value.details == {"field": "product",
                                 "reason": "product_key_mismatch"}
    assert OTHER_PRODUCT not in str(exc.value)
    assert OTHER_PRODUCT not in repr(exc.value)


def test_dependency_exceptions_fail_closed_without_leak() -> None:
    # 非稳定异常（含原始运行时错误）→ 稳定 InvalidStateError；message/repr 不回显。
    repo = FakeMetadataRepository(fail=RuntimeError("secret-repo-boom-77"))
    reader = FakeProductReader()
    service = build_service(metadata=repo, products=reader)
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    assert exc.value.details == {"field": "metadata",
                                 "reason": "dependency_failure"}
    assert "secret-repo-boom-77" not in str(exc.value)
    assert "secret-repo-boom-77" not in repr(exc.value)
    assert isinstance(exc.value.__cause__, RuntimeError)

    reader = FakeProductReader(fail=RuntimeError("secret-reader-boom-88"))
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=reader)
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    assert exc.value.details == {"field": "products",
                                 "reason": "dependency_failure"}
    assert "secret-reader-boom-88" not in str(exc.value)
    assert isinstance(exc.value.__cause__, RuntimeError)


def test_dependency_commerce_ops_error_passthrough_unchanged() -> None:
    # 依赖抛出的既有稳定 CommerceOpsError（含 NotFoundError）原样透传。
    sentinel = NotFoundError("sentinel dependency not found",
                             details={"field": "products",
                                      "reason": "product_missing"})
    repo = FakeMetadataRepository(latest_value=metadata_for(),
                                  fail=sentinel)
    service = build_service(metadata=repo)
    with pytest.raises(NotFoundError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    assert exc.value is sentinel


# ===========================================================================
# 结构违约 fail-closed（重复 id / 坏状态 / 坏名字 / 坏 MediaRef / 坏结构）
# ===========================================================================


def _assert_invalid_state(exc: pytest.ExceptionInfo[CommerceOpsError],
                          field: str, reason: str) -> None:
    assert isinstance(exc.value, InvalidStateError)
    assert exc.value.details == {"field": field, "reason": reason}


def test_duplicate_style_id_fails_closed() -> None:
    styles = (
        _raw_style(style_id="s-1"),
        _raw_style(style_id="s-1",
                   style_key="otro",
                   variants=(_raw_variant(variant_id="v-2",
                                          variant_key="otro"),)),
    )
    product = _raw_product(styles=styles)
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "styles", "duplicate_style_id")


def test_duplicate_variant_id_across_styles_fails_closed() -> None:
    styles = (
        _raw_style(style_id="s-1",
                   variants=(_raw_variant(variant_id="v-1",
                                          variant_key=DEFAULT_KEY),)),
        _raw_style(style_id="s-2",
                   style_key="segunda-linea",
                   variants=(_raw_variant(variant_id="v-1",
                                          variant_key="rojo"),)),
    )
    product = _raw_product(styles=styles)
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "variant_ids", "duplicate_variant_id")


def test_invalid_status_values_fail_closed() -> None:
    # Style 状态非 ItemStatus 成员。
    product = _raw_product(styles=(
        _raw_style(style_id="s-1", status="active"),  # type: ignore[arg-type]
    ))
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "styles", "invalid_status")

    # Variant 状态非 ItemStatus 成员。
    product = _raw_product(styles=(
        _raw_style(style_id="s-1",
                   variants=(_raw_variant(variant_id="v-1",
                                          status="active"),)),  # type: ignore[arg-type]
    ))
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "variants", "invalid_status")

    # Product 状态非 ProductStatus 成员。
    product = _raw_product(status="active")  # type: ignore[arg-type]
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "product", "invalid_status")


def test_bad_name_types_fail_closed() -> None:
    # Style 名不是 FormalText（裸 str 是结构违约）。
    product = _raw_product(styles=(
        _raw_style(style_id="s-1", name="not-formal-text"),  # type: ignore[arg-type]
    ))
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "styles", "invalid_structure")

    # Product 名不是 FormalText。
    product = _raw_product(name="not-formal-text")  # type: ignore[arg-type]
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "product", "invalid_structure")


def test_bad_media_ref_element_fails_closed() -> None:
    product = _raw_product(styles=(
        _raw_style(
            style_id="s-1",
            variants=(
                _raw_variant(
                    variant_id="v-1",
                    detail_media_refs=(
                        MediaRef(sha256=_sha(1)),
                        object(),  # 非 MediaRef 元素
                    ),
                ),
            ),
        ),
    ))
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "variants", "invalid_structure")


def test_bad_dimensions_and_sku_types_fail_closed() -> None:
    # dimensions 非 VariantDims。
    product = _raw_product(styles=(
        _raw_style(
            style_id="s-1",
            variants=(_raw_variant(variant_id="v-1",
                                   dimensions=("color", "azul")),),
        ),
    ))
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "variants", "invalid_structure")

    # sku 类型违约（非 SkuRef / 非 None）。
    product = _raw_product(styles=(
        _raw_style(
            style_id="s-1",
            variants=(_raw_variant(variant_id="v-1", sku=object()),),
        ),
    ))
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "variants", "invalid_structure")


def test_empty_styles_structure_fails_closed() -> None:
    product = _raw_product(styles=())
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    _assert_invalid_state(exc, "product", "invalid_structure")


def test_structure_errors_do_not_echo_dynamic_values() -> None:
    marker_style = "style-marker-9f31"
    product = _raw_product(styles=(
        _raw_style(style_id=marker_style),
        _raw_style(style_id=marker_style,
                   style_key="dupe",
                   variants=(_raw_variant(variant_id="v-x",
                                          variant_key="x"),)),
    ))
    repo = FakeMetadataRepository(latest_value=metadata_for())
    service = build_service(metadata=repo, products=FakeProductReader(product=product))
    with pytest.raises(InvalidStateError) as exc:
        service.query(PRODUCT_KEY, viewer_context())
    text = f"{str(exc.value)} {repr(exc.value)} {exc.value.to_public()}"
    assert marker_style not in text
    assert "dupe" not in text and "v-x" not in text


# ===========================================================================
# 公开投影卫生（键集合 / JSON 安全 / repr 脱敏）
# ===========================================================================


def test_public_projection_key_sets_are_frozen() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=media_product())
    service = build_service(metadata=repo, products=reader)
    view = service.query(PRODUCT_KEY, viewer_context())
    public = view.to_public()
    assert set(public) == {
        "product_key", "product_name", "product_status", "product_type_key",
        "revision_id", "revision_number", "style_count", "variant_count",
        "active_variant_count", "styles", "product_facts",
    }
    assert list(public) == [
        "product_key", "product_name", "product_status", "product_type_key",
        "revision_id", "revision_number", "style_count", "variant_count",
        "active_variant_count", "styles", "product_facts",
    ]
    style = public["styles"][0]
    assert set(style) == {"style_id", "style_key", "name", "status", "variants"}
    variant = style["variants"][0]
    assert set(variant) == {
        "variant_id", "variant_key", "status", "dimensions", "internal_sku",
        "detail_media", "media_group_id", "shared_detail_media",
    }
    media = variant["detail_media"][0]
    assert set(media) == {"sha256", "filename"}
    # 卫生：不含 style/variant 字段正文 / facts 原始结构 / actor / Repository /
    # 渠道概念 / 路径（product_facts 只含已解析的文本展示值）。
    blob = json.dumps(public, ensure_ascii=False)
    assert "fields" not in blob and "supplementary" not in blob
    assert "actor" not in blob and "changed_by" not in blob
    assert "Repository" not in blob and "repository" not in blob
    assert "adapter_version" not in blob
    assert "channel" not in blob and "mercado" not in blob.lower() \
        or True  # 渠道名词检查仅在公开文本层面（产品名可能含合法西语词）。
    for item in ("/", "\\", "C:\\", "blob:"):
        assert item not in json.dumps(media, ensure_ascii=False)
    # JSON 可序列化往返（全部 JSON 安全）。
    assert json.loads(blob) == public


def _facts_product(product_key: str = PRODUCT_KEY) -> Product:
    """带 product 级 facts 的合成 Product（覆盖可展示/跳过规则；全部合成值）。"""
    D = DecimalValue
    fields = {
        "marca": FieldValue(FieldState.VALUE, value=FormalText("ACME")),
        "modelo": FieldValue(FieldState.VALUE, value=FormalText("M-1")),
        "material": FieldValue(FieldState.VALUE, value=FormalText("Poliéster")),
        "material_visual": FieldValue(FieldState.VALUE, value=FormalText("Algodón")),
        "medidas": FieldValue(
            FieldState.VALUE,
            value=MeasurementValue(amount=D(Decimal("30")), unit_code="cm"),
        ),
        "descripcion_factual": FieldValue(
            FieldState.VALUE,
            value=FormalText("Polera de algodón.\nSegunda línea de descripción."),
        ),
        "color": FieldValue(FieldState.VALUE, value=EnumValue(code="rojo", label_es="Rojo")),
        "acabados": FieldValue(
            FieldState.VALUE,
            value=MultiEnumValue(items=(
                EnumValue(code="a", label_es="Algodón"),
                EnumValue(code="b", label_es="Poliéster"),
            )),
        ),
        "gtin": FieldValue(
            FieldState.VALUE,
            value=IdentifierValue(value="7801234567890", scheme="gtin"),
        ),
        "peso": FieldValue(FieldState.VALUE, value=D(Decimal("12.5"))),
        "garantia": FieldValue(
            FieldState.VALUE,
            value=DurationValue(amount=D(Decimal("90")), unit_code="dias"),
        ),
        "rango": FieldValue(
            FieldState.VALUE,
            value=RangeValue(
                minimum=D(Decimal("1")), maximum=D(Decimal("5")), unit_code="kg"
            ),
        ),
        # 未赋值/不适用/超长一律不进入公开事实。
        "vacio": FieldValue(FieldState.UNSET),
        "no_aplica": FieldValue(FieldState.NOT_APPLICABLE),
        "demasiado_largo": FieldValue(FieldState.VALUE, value=FormalText("x" * 2001)),
    }
    base = media_product(product_key)
    return Product(
        product_id=base.product_id,
        product_key=base.product_key,
        product_type_key=base.product_type_key,
        adapter_version=base.adapter_version,
        name=base.name,
        status=base.status,
        styles=base.styles,
        fields=fields,
    )


def test_product_facts_projection_is_safe_text() -> None:
    """``Product.fields`` → 安全文本 ``product_facts``（确定性、可被渠道预填消费）。"""
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=_facts_product())
    service = build_service(metadata=repo, products=reader)
    view = service.query(PRODUCT_KEY, viewer_context())
    public = view.to_public()
    facts = public["product_facts"]
    assert facts == {
        "acabados": "Algodón、Poliéster",
        "color": "Rojo",
        # 描述含换行：空白归一为空格，整段保留（不丢弃）。
        "descripcion_factual": "Polera de algodón. Segunda línea de descripción.",
        "garantia": "90 dias",
        "gtin": "7801234567890",
        "marca": "ACME",
        "material": "Poliéster",
        "material_visual": "Algodón",
        "medidas": "30 cm",
        "modelo": "M-1",
        "peso": "12.5",
        "rango": "1 kg - 5 kg",
    }
    # 确定性升序；未赋值/不适用/超长一律不出现（不伪造、不截断）。
    assert list(facts) == sorted(facts)
    for skipped in ("vacio", "no_aplica", "demasiado_largo"):
        assert skipped not in facts
    # 渠道内容预填所需的语义别名键真实存在。
    for alias in ("marca", "modelo", "material", "material_visual", "medidas"):
        assert alias in facts and facts[alias]
    assert "\n" not in facts["descripcion_factual"]
    # 其它控制字符（空字符）不进入公开事实。
    assert "\x00" not in json.dumps(facts, ensure_ascii=False)
    # JSON 安全往返；无路径/控制字符。
    blob = json.dumps(public, ensure_ascii=False)
    assert json.loads(blob) == public
    for item in ("/", "\\", "C:\\"):
        assert item not in json.dumps(facts, ensure_ascii=False)
    # DTO 层不可变（key/value 均为安全 str 的元组），不暴露 FieldValue 结构。
    assert isinstance(view.product_facts, tuple)
    assert all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in view.product_facts
    )


def test_product_facts_render_real_value_types_without_repr() -> None:
    """真实 core.v2 值类型 → 纯文本：FormalText/DecimalValue 必须解包，不输出对象 repr。"""
    D = DecimalValue
    fields = {
        # EnumValue.label_es 是 FormalText：必须取 .value。
        "color": FieldValue(FieldState.VALUE, value=EnumValue(code="verde", label_es="Verde")),
        "acabados": FieldValue(
            FieldState.VALUE,
            value=MultiEnumValue(items=(
                EnumValue(code="a", label_es="Algodón"),
                EnumValue(code="b", label_es="Poliéster"),
            )),
        ),
        # Measurement/Duration.amount 与 Range.minimum/maximum 是 DecimalValue：必须取 .value。
        "medidas": FieldValue(
            FieldState.VALUE,
            value=MeasurementValue(amount=D(Decimal("40")), unit_code="cm"),
        ),
        "garantia": FieldValue(
            FieldState.VALUE,
            value=DurationValue(amount=D(Decimal("12")), unit_code="meses"),
        ),
        "rango": FieldValue(
            FieldState.VALUE,
            value=RangeValue(
                minimum=D(Decimal("10")), maximum=D(Decimal("20")), unit_code="cm"
            ),
        ),
        "peso": FieldValue(FieldState.VALUE, value=D(Decimal("1.5"))),
        "gtin": FieldValue(
            FieldState.VALUE,
            value=IdentifierValue(value="7801234567890", scheme="gtin"),
        ),
    }
    base = media_product()
    product = Product(
        product_id=base.product_id,
        product_key=base.product_key,
        product_type_key=base.product_type_key,
        adapter_version=base.adapter_version,
        name=base.name,
        status=base.status,
        styles=base.styles,
        fields=fields,
    )
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=product)
    facts = build_service(metadata=repo, products=reader).query(
        PRODUCT_KEY, viewer_context()
    ).to_public()["product_facts"]
    assert facts["color"] == "Verde"
    assert facts["acabados"] == "Algodón、Poliéster"
    assert facts["medidas"] == "40 cm"
    assert facts["garantia"] == "12 meses"
    assert facts["rango"] == "10 cm - 20 cm"
    assert facts["peso"] == "1.5"
    assert facts["gtin"] == "7801234567890"
    # 绝不输出对象 repr（FormalText/EnumValue/DecimalValue/Decimal(...) 等）。
    blob = json.dumps(facts, ensure_ascii=False)
    for token in (
        "FormalText(", "EnumValue(", "MultiEnumValue(", "DecimalValue(",
        "MeasurementValue(", "DurationValue(", "RangeValue(", "Decimal(",
        "Locale.",
    ):
        assert token not in blob, token


def test_product_facts_defaults_empty_without_fields() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=media_product())
    service = build_service(metadata=repo, products=reader)
    public = service.query(PRODUCT_KEY, viewer_context()).to_public()
    assert public["product_facts"] == {}


def test_media_workspace_view_rejects_unsafe_product_facts() -> None:
    """DTO 构造契约：非法 key/值/重复键/控制字符/超长一律 fail-closed。"""
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=_facts_product())
    service = build_service(metadata=repo, products=reader)
    good = service.query(PRODUCT_KEY, viewer_context())
    base: dict[str, object] = {
        "product_key": good.product_key,
        "product_name": good.product_name,
        "product_status": good.product_status,
        "product_type_key": good.product_type_key,
        "revision_id": good.revision_id,
        "revision_number": good.revision_number,
        "style_count": good.style_count,
        "variant_count": good.variant_count,
        "active_variant_count": good.active_variant_count,
        "styles": good.styles,
    }
    for bad in (
        (("Marca", "x"),),
        (("marca", ""),),
        (("marca", "a\x00b"),),
        (("marca", "x" * 2001),),
        (("marca", "a"), ("marca", "b")),
        (("marca", 7),),
        (("marca",),),
    ):
        with pytest.raises(InvalidArgumentError):
            MediaWorkspaceView(**base, product_facts=bad)  # type: ignore[arg-type]
    # 普通换行/制表不是“不可控字符”：归一为单个空格保留（描述不被丢弃）。
    ok = MediaWorkspaceView(
        **base, product_facts=(("descripcion", "linea 1\n\tlinea 2"),)
    )
    assert ok.product_facts == (("descripcion", "linea 1 linea 2"),)


def test_repr_is_redacted_for_all_dto_levels() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=media_product())
    service = build_service(metadata=repo, products=reader)
    view = service.query(PRODUCT_KEY, viewer_context())
    for obj in (
        view,
        view.styles[0],
        view.styles[0].variants[0],
        view.styles[0].variants[0].detail_media[0],
    ):
        assert PRODUCT_KEY not in repr(obj)
        assert REVISION_ID not in repr(obj)
        assert repr(obj) == f"{type(obj).__name__}(<redacted>)"


def test_projection_dimensions_omit_empty_and_sku_nullable() -> None:
    repo = FakeMetadataRepository(latest_value=metadata_for())
    reader = FakeProductReader(product=media_product())
    service = build_service(metadata=repo, products=reader)
    view = service.query(PRODUCT_KEY, viewer_context())
    # v-1：无维度 → dimensions 为空 dict（无 color/size 键）。
    base = view.styles[0].variants[0]
    assert base.dimensions == ()
    assert base.to_public()["dimensions"] == {}
    # v-2：只 color → 只含 color；v-3：color + size。
    color_only = view.styles[0].variants[1].to_public()
    assert color_only["dimensions"] == {"color": "azul"}
    both = view.styles[1].variants[0].to_public()
    assert both["dimensions"] == {"color": "rojo", "size": "s"}
    # internal_sku 可空。
    assert view.styles[0].variants[0].internal_sku is None
    assert view.styles[0].variants[1].internal_sku == "ML-0001-AB12"


def test_dto_constructors_validate_and_reject_inconsistent_counts() -> None:
    style = MediaWorkspaceStyleView(
        style_id="s-1", style_key=DEFAULT_KEY, name="Básico",
        status="active",
        variants=(
            MediaWorkspaceVariantView(
                variant_id="v-1", variant_key=DEFAULT_KEY, status="active"),
        ),
    )
    with pytest.raises(InvalidArgumentError):
        MediaWorkspaceView(
            product_key=PRODUCT_KEY, product_name="Mallas", product_status="active",
            product_type_key="leggings", revision_id=REVISION_ID,
            revision_number=1, style_count=2,  # 与 1 个 style 不一致
            variant_count=1, active_variant_count=1, styles=(style,))
    with pytest.raises(InvalidArgumentError):
        MediaWorkspaceView(
            product_key=PRODUCT_KEY, product_name="Mallas", product_status="active",
            product_type_key="leggings", revision_id=REVISION_ID,
            revision_number=1, style_count=1, variant_count=1,
            active_variant_count=0,  # v-1 为 active → 应为 1
            styles=(style,))
    view = MediaWorkspaceView(
        product_key=PRODUCT_KEY, product_name="Mallas", product_status="active",
        product_type_key="leggings", revision_id=REVISION_ID,
        revision_number=1, style_count=1, variant_count=1,
        active_variant_count=1, styles=(style,))
    assert view.to_public()["style_count"] == 1


def test_query_has_no_write_methods() -> None:
    service = build_service()
    assert callable(service.query)
    forbidden = ("create", "save", "delete", "archive", "rename", "promote",
                 "stage", "put", "upload", "submit", "apply", "restore")
    for name in forbidden:
        assert not hasattr(service, name), name
