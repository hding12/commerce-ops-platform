"""S4-02C3 MediaProductContextAdapter 定向测试（合成 fake，不读正式数据）。

覆盖（对应任务验收标准）：

- 模块纯净性：只导入标准库 / ``core.v2`` / ``application.contracts`` /
  ``application.media.hero_service``，源码无 IO/环境/路径/repr 泄漏 token；
  不导入具体 SQLite/Files/codec 实现。
- 单一适配器结构：构造注入 ``RevisionMetadataRepository`` 与最小
  ``ProductRevisionReader``，均按 runtime_checkable Protocol 在构造期验证；
  同一实例同时 conform ``gallery_service.ProductExistenceQuery`` 与
  ``hero_service.HeroProductContextQuery`` 两个媒体只读查询 Port。
- 每次调用只读取一次该 Product 的 latest RevisionMetadata（断言调用次数与
  参数，含 reader 只按 ``metadata.product_key`` / ``metadata.revision_id``
  读取一次）；latest 缺失 → ``exists`` False / ``get_context`` None。
- latest 存在：身份漂移 fail-closed；reader 返回 None（权威 Revision 缺失）/
  坏类型 / ``product_key`` 漂移均 fail-closed（稳定错误），**不**伪装成
  Product 不存在、**不**静默修复。
- ``get_context``：variant_ids = 全部 Style 下全部已知 Variant（含 archived），
  active_variant_ids = Style 与 Variant 均为 ``ItemStatus.ACTIVE`` 的子集；
  重复 variant_id / 坏状态 / 结构违约 / 上下文构造失败一律 fail-closed。
- 错误模型：全部为既有稳定 ``CommerceOpsError``；message/details 静态，
  公开输出不回显非法 product_key / revision_id / variant_id / 底层异常文本；
  依赖抛出的既有稳定 CommerceOpsError 原样透传。
- 只使用合成 fake 与显式构造；不读取/修改正式 workspace / secrets / state /
  logs / 媒体 / 生产数据。
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from core.v2 import (
    DEFAULT_KEY,
    ItemStatus,
    Product,
    ProductStatus,
    Style,
    Variant,
    VariantDims,
)

from commerce_ops.adapters.product_core.media_context_adapter import (
    MediaProductContextAdapter,
    ProductRevisionReader,
)
from commerce_ops.application.contracts import (
    CommerceOpsError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    RevisionMetadata,
    RevisionMetadataRepository,
)
from commerce_ops.application.media.gallery_service import ProductExistenceQuery
from commerce_ops.application.media.hero_service import (
    HeroProductContext,
    HeroProductContextQuery,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODULE_PATH = _SRC / "commerce_ops" / "adapters" / "product_core" / \
    "media_context_adapter.py"

PRODUCT_KEY = "bufandas-suaves"
OTHER_PRODUCT = "poleras-algodon"
REVISION_ID = "rev-0001"

#: 适配器源码禁止出现的旁路/副作用/泄漏 token（防止 sys.path hack / shell /
#: HTTP / 环境依赖 / 自动 repr 泄漏）。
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


def metadata_for(
    *,
    product_key: str = PRODUCT_KEY,
    revision_id: str = REVISION_ID,
    revision_number: int = 1,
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


def mixed_product(product_key: str = PRODUCT_KEY) -> Product:
    """活动/归档组合 Product：活动 Style 含活动+归档 Variant；归档 Style 含
    活动+归档 Variant（归档 Style 的活动子项被父级遮蔽，不计入有效活动）。"""
    return Product(
        product_id="p-9002",
        product_key=product_key,
        product_type_key="leggings",
        adapter_version="1",
        name="Mallas pack",
        styles=(
            Style(
                style_id="s-1",
                style_key=DEFAULT_KEY,
                name="Básico",
                variants=(
                    Variant(variant_id="v-1", variant_key=DEFAULT_KEY),
                    Variant(
                        variant_id="v-2",
                        variant_key="azul",
                        status=ItemStatus.ARCHIVED,
                        dimensions=VariantDims(color="azul"),
                    ),
                ),
            ),
            Style(
                style_id="s-2",
                style_key="paquete-duo",
                name="Paquete doble",
                status=ItemStatus.ARCHIVED,
                variants=(
                    Variant(
                        variant_id="v-3",
                        variant_key="rojo",
                        status=ItemStatus.ACTIVE,
                        dimensions=VariantDims(color="rojo"),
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


def _raw_product(
    *,
    product_key: str = PRODUCT_KEY,
    styles: tuple[object, ...] = (),
) -> Product:
    """绕过 core.v2 结构校验的 Product 形状（只填充适配器读取的字段）。

    仅供违约测试构造坏形状（重复 variant_id / 坏状态等）；正常路径一律走真实
    ``core.v2`` 构造（结构不变量由领域校验）。
    """
    product = object.__new__(Product)
    for name, value in (
        ("product_id", "p-raw"),
        ("product_key", product_key),
        ("legacy_key", False),
        ("product_type_key", "leggings"),
        ("adapter_version", "1"),
        ("name", "Producto sintético"),
        ("status", ProductStatus.ACTIVE),
        ("fields", {}),
        ("styles", tuple(styles)),
        ("supplementary_facts", ()),
    ):
        object.__setattr__(product, name, value)
    return product


def _raw_style(
    *,
    status: object = ItemStatus.ACTIVE,
    variants: tuple[object, ...] = (),
) -> Style:
    """绕过 Style 构造校验的形状（只填充适配器读取的 status/variants）。"""
    style = object.__new__(Style)
    object.__setattr__(style, "status", status)
    object.__setattr__(style, "variants", tuple(variants))
    return style


def _raw_variant(
    *,
    variant_id: object = "v-1",
    status: object = ItemStatus.ACTIVE,
) -> Variant:
    """绕过 Variant 构造校验的形状（只填充适配器读取的 variant_id/status）。"""
    variant = object.__new__(Variant)
    object.__setattr__(variant, "variant_id", variant_id)
    object.__setattr__(variant, "status", status)
    return variant


# ---------------------------------------------------------------------------
# 合成 fake（类方法形态，保证 runtime_checkable isinstance 成立）
# ---------------------------------------------------------------------------


class RecordingMetadataRepository:
    """RevisionMetadataRepository fake：latest 由预置行提供；记录全部调用。"""

    def __init__(self) -> None:
        self.latest_rows: dict[str, RevisionMetadata] = {}
        self.calls: list[tuple[str, object]] = []
        self.failure: BaseException | None = None

    def fail_with(self, exc: BaseException) -> None:
        self.failure = exc

    def create(self, record: RevisionMetadata) -> None:
        self.calls.append(("create", record))

    def get(self, revision_id: str) -> RevisionMetadata | None:
        self.calls.append(("get", revision_id))
        return None

    def latest(self, product_key: str) -> RevisionMetadata | None:
        self.calls.append(("latest", product_key))
        if self.failure is not None:
            raise self.failure
        return self.latest_rows.get(product_key)

    def list_for_product(
        self, product_key: str, *, limit: int | None = None,
    ) -> tuple[RevisionMetadata, ...]:
        self.calls.append(("list_for_product", product_key))
        return ()


class RecordingProductReader:
    """最小 Product Revision reader fake：按 (product_key, revision_id) 返回。"""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Product] = {}
        self.calls: list[tuple[str, str]] = []
        self.failure: BaseException | None = None

    def fail_with(self, exc: BaseException) -> None:
        self.failure = exc

    def get(self, product_key: str, revision_id: str) -> Product | None:
        self.calls.append((product_key, revision_id))
        if self.failure is not None:
            raise self.failure
        return self.rows.get((product_key, revision_id))


def build_adapter(
    metadata: RecordingMetadataRepository | None = None,
    products: RecordingProductReader | None = None,
) -> tuple[
    MediaProductContextAdapter,
    RecordingMetadataRepository,
    RecordingProductReader,
]:
    """构造标准适配器 + 两个记录型 fake；调用方随后 seed 数据。"""
    meta = metadata if metadata is not None else RecordingMetadataRepository()
    reader = products if products is not None else RecordingProductReader()
    return MediaProductContextAdapter(metadata=meta, products=reader), meta, reader


def _seed(
    meta: RecordingMetadataRepository,
    reader: RecordingProductReader,
    *,
    product: Product,
    row: RevisionMetadata,
) -> None:
    """按同一 (product_key, revision_id) 预置元数据行与解码 Product。"""
    meta.latest_rows[row.product_key] = row
    reader.rows[(row.product_key, row.revision_id)] = product


def _public_text(exc: BaseException) -> str:
    """公开输出串联（str + to_public），用于断言不回显动态值/底层异常文本。"""
    public = exc.to_public() if hasattr(exc, "to_public") else {}
    return " ".join((str(exc), json.dumps(public, sort_keys=True)))


# --------------------------------------------------------------------------
# 模块纯净性 / 表面
# --------------------------------------------------------------------------


def test_module_imports_only_allowed_packages() -> None:
    """AST 导入审计：只允许标准库 / core.v2 / contracts / media.hero_service。

    适配器不得导入具体 SQLite/Files/codec（runtime.v2_product_store /
    revision_adapter）或任何 infrastructure/adapters/web 实现。
    """
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    allowed_prefixes = (
        "core.v2",
        "commerce_ops.application.contracts",
        "commerce_ops.application.media.hero_service",
    )
    seen: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                seen.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                is_allowed = (
                    node.module == "__future__"
                    or (node.module is not None
                        and node.module in sys.stdlib_module_names)
                    or (node.module is not None
                        and node.module.startswith(allowed_prefixes))
                )
                assert is_allowed, (
                    f"absolute import outside stdlib: {node.module}")
                seen.append(node.module or "")
            else:  # pragma: no cover - 本模块不使用相对导入
                pytest.fail("relative imports are not allowed")
    banned = (
        "commerce_ops.infrastructure",
        "commerce_ops.adapters",
        "commerce_ops.web",
        "commerce_ops.cli",
        "commerce_ops.application.mutation",
        "commerce_ops.application.system",
        "commerce_ops.application.media.gallery_service",
        "runtime",
        "product_ingest",
        "PIL",
        "sqlite3",
    )
    assert all(not name.startswith(prefix)
               for name in seen for prefix in banned)
    assert any(name.startswith("core.v2") for name in seen)


def test_module_source_has_no_io_env_or_leak_tokens() -> None:
    """适配器源码不含 IO/环境/路径/shell/网络/repr 泄漏 token。"""
    source = _MODULE_PATH.read_text(encoding="utf-8")
    for token in BANNED_SOURCE_TOKENS:
        assert token not in source, f"banned source token present: {token}"
    # 动态值绝不进入 f-string 错误消息（公开错误只拼静态文本）。
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith(("raise ", "return _invalid", "return _state")):
            assert "f\"" not in line and "f'" not in line, line


def test_reader_protocol_is_runtime_checkable_and_fakes_conform() -> None:
    import typing

    assert isinstance(ProductRevisionReader, type)
    assert issubclass(ProductRevisionReader, typing.Protocol)
    assert getattr(ProductRevisionReader, "_is_protocol", False)
    assert getattr(ProductRevisionReader, "_is_runtime_protocol", False)
    assert isinstance(RecordingProductReader(), ProductRevisionReader)
    assert isinstance(RecordingMetadataRepository(),
                      RevisionMetadataRepository)
    # 缺 latest 方法的对象不满足 RevisionMetadataRepository。
    class _NoLatest:
        def create(self, record: RevisionMetadata) -> None:
            raise NotImplementedError

        def get(self, revision_id: str) -> RevisionMetadata | None:
            return None

        def list_for_product(self, product_key: str, *, limit: int | None = None):
            return ()

    assert not isinstance(_NoLatest(), RevisionMetadataRepository)
    assert not isinstance(object(), ProductRevisionReader)


def test_adapter_conforms_to_media_query_ports() -> None:
    """同一实例结构 conform 两个媒体只读查询 Port（组合根可直接注入）。"""
    adapter, _meta, _reader = build_adapter()
    assert isinstance(adapter, ProductExistenceQuery)
    assert isinstance(adapter, HeroProductContextQuery)


def test_constructor_rejects_wrong_dependency_types() -> None:
    """构造期按 runtime_checkable Protocol 拒绝缺方法/坏类型依赖。"""
    meta = RecordingMetadataRepository()
    reader = RecordingProductReader()

    def build(metadata: object, products: object) -> None:
        MediaProductContextAdapter(metadata=metadata,  # type: ignore[arg-type]
                                   products=products)  # type: ignore[arg-type]

    build(meta, reader)  # 标准 fake 通过
    with pytest.raises(InvalidArgumentError) as exc:
        build(None, reader)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "metadata"
    assert exc.value.details["reason"] == "dependency_invalid"
    with pytest.raises(InvalidArgumentError) as exc:
        build(meta, None)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "products"
    assert exc.value.details["reason"] == "dependency_invalid"
    with pytest.raises(InvalidArgumentError) as exc:
        build(object(), reader)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "metadata"
    with pytest.raises(InvalidArgumentError) as exc:
        build(meta, object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "products"


# --------------------------------------------------------------------------
# latest 缺失 → False / None
# --------------------------------------------------------------------------


def test_exists_is_false_when_latest_metadata_missing() -> None:
    """latest 缺失 → exists False；只读一次 latest、零 reader 调用。"""
    adapter, meta, reader = build_adapter()
    assert adapter.exists(PRODUCT_KEY) is False
    assert meta.calls == [("latest", PRODUCT_KEY)]
    assert reader.calls == []


def test_get_context_is_none_when_latest_metadata_missing() -> None:
    """latest 缺失 → get_context None；只读一次 latest、零 reader 调用。"""
    adapter, meta, reader = build_adapter()
    assert adapter.get_context(PRODUCT_KEY) is None
    assert meta.calls == [("latest", PRODUCT_KEY)]
    assert reader.calls == []


def test_bad_product_key_arguments_fail_closed_before_any_read() -> None:
    """非法 product_key 参数（类型/空/控制字符）稳定拒绝且不回显输入。"""
    adapter, meta, reader = build_adapter()
    for bad in (None, 42, "", "   ", "mal\nclave", "mal\x00clave"):
        with pytest.raises(InvalidArgumentError) as exc:
            adapter.exists(bad)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "product_key"
        assert exc.value.details["reason"] == "product_key_invalid"
        assert repr(bad) not in _public_text(exc.value)
        with pytest.raises(InvalidArgumentError) as exc:
            adapter.get_context(bad)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "product_key_invalid"
    assert meta.calls == []
    assert reader.calls == []


# --------------------------------------------------------------------------
# latest 存在：严格解码 + 身份核验后才 True / 返回上下文
# --------------------------------------------------------------------------


def test_exists_true_only_after_strict_decode_and_identity() -> None:
    """有效最小 Product：exists True；latest/reader 各恰一次且参数正确。"""
    adapter, meta, reader = build_adapter()
    _seed(meta, reader,
          row=metadata_for(), product=minimal_product())
    assert adapter.exists(PRODUCT_KEY) is True
    assert meta.calls == [("latest", PRODUCT_KEY)]
    assert reader.calls == [(PRODUCT_KEY, REVISION_ID)]


def test_get_context_valid_minimal_product() -> None:
    """有效空 Product：返回上下文，variant_ids == active_variant_ids。"""
    adapter, meta, reader = build_adapter()
    _seed(meta, reader,
          row=metadata_for(), product=minimal_product())
    context = adapter.get_context(PRODUCT_KEY)
    assert isinstance(context, HeroProductContext)
    assert context.product_key == PRODUCT_KEY
    assert context.variant_ids == frozenset({"v-1"})
    assert context.active_variant_ids == frozenset({"v-1"})
    assert meta.calls == [("latest", PRODUCT_KEY)]
    assert reader.calls == [(PRODUCT_KEY, REVISION_ID)]


def test_get_context_mixed_active_and_archived_styles_and_variants() -> None:
    """活动/归档组合：known 含全部（含 archived）；active 只含双 ACTIVE。"""
    adapter, meta, reader = build_adapter()
    _seed(meta, reader,
          row=metadata_for(), product=mixed_product())
    context = adapter.get_context(PRODUCT_KEY)
    assert isinstance(context, HeroProductContext)
    assert context.product_key == PRODUCT_KEY
    assert context.variant_ids == frozenset({"v-1", "v-2", "v-3", "v-4"})
    # v-3 虽 ACTIVE 但父 Style ARCHIVED（父级遮蔽）；v-2 归档；只有 v-1 双 ACTIVE。
    assert context.active_variant_ids == frozenset({"v-1"})
    for known_id in ("v-1", "v-2", "v-3", "v-4"):
        assert context.is_known(known_id)
    assert context.is_active("v-1")
    for inactive_id in ("v-2", "v-3", "v-4"):
        assert not context.is_active(inactive_id)
    assert meta.calls == [("latest", PRODUCT_KEY)]
    assert reader.calls == [(PRODUCT_KEY, REVISION_ID)]


def test_each_call_reads_latest_once_without_cross_call_caching() -> None:
    """每次调用独立读取 latest + reader（无缓存；调用次数可精确断言）。"""
    adapter, meta, reader = build_adapter()
    _seed(meta, reader,
          row=metadata_for(), product=minimal_product())
    assert adapter.exists(PRODUCT_KEY) is True
    context = adapter.get_context(PRODUCT_KEY)
    assert context is not None
    assert adapter.get_context(PRODUCT_KEY) is not None
    assert meta.calls == [("latest", PRODUCT_KEY)] * 3
    assert reader.calls == [(PRODUCT_KEY, REVISION_ID)] * 3
    # 全程没有任何写/列表/按 revision_id 查询调用。
    assert all(kind == "latest" for kind, _arg in meta.calls)


# --------------------------------------------------------------------------
# latest / Product 身份与类型违约：fail-closed（不伪装不存在）
# --------------------------------------------------------------------------


def test_latest_metadata_drift_fails_closed() -> None:
    """latest 元数据 product_key 与请求不一致 → 稳定错误，零 reader 调用。"""
    adapter, meta, reader = build_adapter()
    # 违约仓库：对 PRODUCT_KEY 的 latest 查询返回了 OTHER_PRODUCT 的行。
    meta.latest_rows[PRODUCT_KEY] = metadata_for(product_key=OTHER_PRODUCT)
    for call in (lambda: adapter.exists(PRODUCT_KEY),
                 lambda: adapter.get_context(PRODUCT_KEY)):
        with pytest.raises(InvalidStateError) as exc:
            call()
        assert exc.value.details["field"] == "metadata"
        assert exc.value.details["reason"] == "product_key_mismatch"
        assert PRODUCT_KEY not in _public_text(exc.value)
        assert OTHER_PRODUCT not in _public_text(exc.value)
    assert meta.calls == [("latest", PRODUCT_KEY)] * 2
    assert reader.calls == []


def test_latest_metadata_bad_type_fails_closed() -> None:
    """latest 返回非 RevisionMetadata → 稳定错误（不回显返回值正文）。"""
    adapter, meta, reader = build_adapter()
    meta.latest_rows[PRODUCT_KEY] = "not-a-metadata"  # type: ignore[assignment]
    with pytest.raises(InvalidStateError) as exc:
        adapter.exists(PRODUCT_KEY)
    assert exc.value.details["field"] == "metadata"
    assert exc.value.details["reason"] == "metadata_invalid"
    assert "not-a-metadata" not in _public_text(exc.value)
    assert reader.calls == []


def test_product_revision_missing_fails_closed_when_latest_exists() -> None:
    """latest 存在但权威 Product 缺失（reader None）→ 稳定错误，非 False/None。"""
    adapter, meta, reader = build_adapter()
    meta.latest_rows[PRODUCT_KEY] = metadata_for()
    # reader 未预置 → get 返回 None（权威 Revision 缺失）。
    for call in (lambda: adapter.exists(PRODUCT_KEY),
                 lambda: adapter.get_context(PRODUCT_KEY)):
        with pytest.raises(InvalidStateError) as exc:
            call()
        assert exc.value.details["field"] == "products"
        assert exc.value.details["reason"] == "revision_missing"
        assert PRODUCT_KEY not in _public_text(exc.value)
        assert REVISION_ID not in _public_text(exc.value)
    assert meta.calls == [("latest", PRODUCT_KEY)] * 2
    assert reader.calls == [(PRODUCT_KEY, REVISION_ID)] * 2


def test_product_bad_type_fails_closed() -> None:
    """reader 返回非 core.v2 Product（坏类型）→ 稳定错误，不伪装不存在。"""
    adapter, meta, reader = build_adapter()
    row = metadata_for()
    meta.latest_rows[PRODUCT_KEY] = row
    reader.rows[(PRODUCT_KEY, REVISION_ID)] = "no-product"  # type: ignore[assignment]
    for call in (lambda: adapter.exists(PRODUCT_KEY),
                 lambda: adapter.get_context(PRODUCT_KEY)):
        with pytest.raises(InvalidStateError) as exc:
            call()
        assert exc.value.details["field"] == "products"
        assert exc.value.details["reason"] == "product_invalid"
        assert "no-product" not in _public_text(exc.value)
    # 坏类型也先用 metadata 身份读取（reader 参数可断言）。
    assert reader.calls == [(PRODUCT_KEY, REVISION_ID)] * 2


def test_product_identity_drift_fails_closed() -> None:
    """解码 Product 的 product_key 与元数据不一致 → 稳定错误。"""
    adapter, meta, reader = build_adapter()
    row = metadata_for(product_key=OTHER_PRODUCT)
    _seed(meta, reader,
          row=row, product=minimal_product(PRODUCT_KEY))  # 行身份 ≠ Product 身份
    # 请求 OTHER_PRODUCT：latest 行匹配，但解码出的 Product 属 PRODUCT_KEY。
    for call in (lambda: adapter.exists(OTHER_PRODUCT),
                 lambda: adapter.get_context(OTHER_PRODUCT)):
        with pytest.raises(InvalidStateError) as exc:
            call()
        assert exc.value.details["field"] == "product"
        assert exc.value.details["reason"] == "product_key_mismatch"
        assert PRODUCT_KEY not in _public_text(exc.value)
        assert OTHER_PRODUCT not in _public_text(exc.value)
    assert reader.calls == [(OTHER_PRODUCT, REVISION_ID)] * 2


# --------------------------------------------------------------------------
# get_context 结构违约：fail-closed（不静默去重/修复）
# --------------------------------------------------------------------------


def test_duplicate_variant_id_fails_closed() -> None:
    """跨 Style 重复 variant_id → 稳定错误；不静默去重。"""
    adapter, meta, reader = build_adapter()
    _seed(
        meta, reader,
        row=metadata_for(),
        product=_raw_product(styles=(
            _raw_style(variants=(_raw_variant(variant_id="v-dup",
                                               status=ItemStatus.ACTIVE),)),
            _raw_style(status=ItemStatus.ARCHIVED,
                       variants=(_raw_variant(variant_id="v-dup",
                                              status=ItemStatus.ARCHIVED),)),
        )),
    )
    with pytest.raises(InvalidStateError) as exc:
        adapter.get_context(PRODUCT_KEY)
    assert exc.value.details["field"] == "variant_ids"
    assert exc.value.details["reason"] == "duplicate_variant_id"
    assert "v-dup" not in _public_text(exc.value)


def test_bad_statuses_fail_closed() -> None:
    """Style/Variant 状态不是 ItemStatus 成员（坏状态）→ 稳定错误。"""
    bad_statuses = (ProductStatus.ACTIVE, "active", None)
    for bad in bad_statuses:
        # variant.status 坏状态。
        adapter, meta, reader = build_adapter()
        _seed(meta, reader,
              row=metadata_for(),
              product=_raw_product(styles=(
                  _raw_style(variants=(_raw_variant(variant_id="v-1",
                                                    status=bad),)),
              )))
        with pytest.raises(InvalidStateError) as exc:
            adapter.get_context(PRODUCT_KEY)
        assert exc.value.details["reason"] == "invalid_status"
        # style.status 坏状态。
        adapter2, meta2, reader2 = build_adapter()
        _seed(meta2, reader2,
              row=metadata_for(),
              product=_raw_product(styles=(
                  _raw_style(status=bad, variants=(
                      _raw_variant(variant_id="v-1",
                                   status=ItemStatus.ACTIVE),)),
              )))
        with pytest.raises(InvalidStateError) as exc:
            adapter2.get_context(PRODUCT_KEY)
        assert exc.value.details["reason"] == "invalid_status"


def test_invalid_product_structure_fails_closed() -> None:
    """Product/Style 结构违约（styles 非 tuple / 子对象坏类型）→ 稳定错误。"""
    # product.styles 非 tuple。
    adapter, meta, reader = build_adapter()
    product = object.__new__(Product)
    object.__setattr__(product, "product_key", PRODUCT_KEY)
    object.__setattr__(product, "styles", [])  # 非 tuple
    meta.latest_rows[PRODUCT_KEY] = metadata_for()
    reader.rows[(PRODUCT_KEY, REVISION_ID)] = product
    with pytest.raises(InvalidStateError) as exc:
        adapter.get_context(PRODUCT_KEY)
    assert exc.value.details["reason"] == "invalid_structure"
    # Style 子对象坏类型（非 core.v2 Style）。
    adapter2, meta2, reader2 = build_adapter()
    _seed(meta2, reader2,
          row=metadata_for(),
          product=_raw_product(styles=("not-a-style",)))
    with pytest.raises(InvalidStateError) as exc:
        adapter2.get_context(PRODUCT_KEY)
    assert exc.value.details["reason"] == "invalid_structure"
    # Variant 子对象坏类型（非 core.v2 Variant）。
    adapter3, meta3, reader3 = build_adapter()
    _seed(meta3, reader3,
          row=metadata_for(),
          product=_raw_product(styles=(
              _raw_style(variants=("not-a-variant",)),)))
    with pytest.raises(InvalidStateError) as exc:
        adapter3.get_context(PRODUCT_KEY)
    assert exc.value.details["reason"] == "invalid_structure"


def test_context_construction_failure_fails_closed() -> None:
    """坏 variant_id 值使 HeroProductContext 构造失败 → 稳定错误且不回显值。"""
    for bad_id in ("", "  ", "bad\nid"):
        adapter, meta, reader = build_adapter()
        _seed(meta, reader,
              row=metadata_for(),
              product=_raw_product(styles=(
                  _raw_style(variants=(_raw_variant(variant_id=bad_id,
                                                    status=ItemStatus.ACTIVE),)),
              )))
        with pytest.raises(CommerceOpsError) as exc:
            adapter.get_context(PRODUCT_KEY)
        assert isinstance(exc.value, (InvalidArgumentError, InvalidStateError))
        assert repr(bad_id) not in _public_text(exc.value)
        assert "bad" not in _public_text(exc.value)


# --------------------------------------------------------------------------
# 底层异常 fail-closed / 稳定错误透传
# --------------------------------------------------------------------------


def test_underlying_nonstable_exceptions_fail_closed() -> None:
    """依赖抛非稳定异常 → 固定稳定 InvalidStateError，不回显底层异常文本。

    底层异常（含 product-core DomainError / 原始运行时错误）只经 ``__cause__``
    保留给受控日志，绝不进入公开输出。
    """
    from core.v2 import InvalidArgumentError as CoreInvalidArgumentError

    # metadata.latest 抛原始 RuntimeError。
    adapter, meta, reader = build_adapter()
    meta.latest_rows[PRODUCT_KEY] = metadata_for()
    meta.fail_with(RuntimeError("boom-metadata"))
    with pytest.raises(InvalidStateError) as exc:
        adapter.exists(PRODUCT_KEY)
    assert exc.value.details["field"] == "metadata"
    assert exc.value.details["reason"] == "dependency_failure"
    assert "boom" not in _public_text(exc.value)
    # reader.get 抛 product-core DomainError（corrupt decode）。
    adapter2, meta2, reader2 = build_adapter()
    meta2.latest_rows[PRODUCT_KEY] = metadata_for()
    reader2.rows[(PRODUCT_KEY, REVISION_ID)] = minimal_product()
    reader2.fail_with(
        CoreInvalidArgumentError("corrupt revision content",
                                 field="product",
                                 details={"reason": "invalid_utf8"}))
    with pytest.raises(InvalidStateError) as exc:
        adapter2.get_context(PRODUCT_KEY)
    assert exc.value.details["field"] == "products"
    assert exc.value.details["reason"] == "dependency_failure"
    assert "corrupt" not in _public_text(exc.value)
    assert "invalid_utf8" not in _public_text(exc.value)
    assert isinstance(exc.value.__cause__, CoreInvalidArgumentError)
    # reader.get 抛原始 ValueError。
    adapter3, meta3, reader3 = build_adapter()
    meta3.latest_rows[PRODUCT_KEY] = metadata_for()
    reader3.fail_with(ValueError("boom-reader"))
    with pytest.raises(InvalidStateError) as exc:
        adapter3.get_context(PRODUCT_KEY)
    assert exc.value.details["field"] == "products"
    assert exc.value.details["reason"] == "dependency_failure"
    assert "boom" not in _public_text(exc.value)


def test_stable_dependency_errors_pass_through_unchanged() -> None:
    """依赖抛既有稳定 CommerceOpsError → 原样透传（不包装、不回显 cause）。"""
    adapter, meta, _reader = build_adapter()
    meta.fail_with(NotFoundError("storage record missing",
                                 details={"reason": "storage_failure"}))
    with pytest.raises(NotFoundError) as exc:
        adapter.exists(PRODUCT_KEY)
    assert exc.value.message == "storage record missing"
    assert exc.value.details["reason"] == "storage_failure"
    assert exc.value.public_code == "not_found"


# --------------------------------------------------------------------------
# 表面 / 只读声明
# --------------------------------------------------------------------------


def test_public_symbols() -> None:
    """公开面只有适配器与最小 reader Protocol。"""
    import commerce_ops.adapters.product_core.media_context_adapter as mod

    assert sorted(mod.__all__) == [
        "MediaProductContextAdapter", "ProductRevisionReader"]
    assert MediaProductContextAdapter is mod.MediaProductContextAdapter
    assert ProductRevisionReader is mod.ProductRevisionReader
