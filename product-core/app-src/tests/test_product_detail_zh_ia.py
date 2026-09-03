"""Task 11A: 商品详情中文信息架构、身份栏与只读商品素材库页面测试。

这些测试只使用临时 workspace，不触碰正式 ``workspace/state``、secrets
或商品媒体内容。验证内容：

- 六区固定导航顺序与中文标签、默认商品资料、ARIA 关联、非默认面板初始 hidden；
- 身份栏只消费 ``model.identity`` / ``model.management_cover`` 安全字段，
  库存未初始化显示“未初始化”而不是 0；
- 商品资料 Gallery 只读：卡片展示 media_url / role_label / style_label /
  variant_label / hero_version_refs / is_management_cover，提供
  role / style / variant 过滤、data-gallery-card / open 与原生 dialog，
  且无上传、替换、删除、排序、激活、归档控件；
- 商品内容（标题、款式、变体、属性值）保留原语言，UI 文案为中文；
- 字段隔离：product_key / asset_key / source_path / 绝对路径 / DB path
  只允许出现在诊断区，普通区不得泄露；
- 旧写功能归位：主图版本与详情图写操作不在商品资料区，页面不引用任何
  media 写接口，且六个职责区彼此独立；
- 模板与 partial 不含内联 script / onclick / style 属性，行为由
  ``static/product_detail.js`` 提供；
- 渲染前后 ``product.json`` 哈希不变，且不产生库存存储副作用。
"""
from __future__ import annotations

import hashlib
import json
import re
from html.parser import HTMLParser
from pathlib import Path

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app

PRODUCT_KEY = "p1"

TAB_ORDER = [
    ("product-data", "商品资料"),
    ("inventory", "库存管理"),
    ("hero-versions", "主图版本"),
    ("detail-media", "详情图管理"),
    ("attributes", "商品属性"),
    ("diagnostics", "诊断"),
]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _media(
    tmp_path: Path,
    name: str,
    *,
    asset_key: str,
    sub_role: str = "hero",
    sort_order: int = 0,
) -> dict:
    """Create a real image file and return its media_assets record."""
    path = tmp_path / "media" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"image-data")
    return {
        "asset_key": asset_key,
        "sub_role": sub_role,
        "sort_order": sort_order,
        "source_path": str(path.resolve()),
    }


def _make_product(
    tmp_path: Path,
    *,
    product_key: str = PRODUCT_KEY,
    product_type: str = "test",
    status: str = "active",
    title: str = "Producto de prueba",
    styles: list[dict] | None = None,
    assets: list[dict] | None = None,
    hero_version_sets: dict | None = None,
    extra: dict | None = None,
) -> dict:
    """Build a product dict with a matching catalog_structure and real files."""
    product = {
        "product_key": product_key,
        "product_type": product_type,
        "status": status,
        "localized_texts": {"title": {"es-CL": title}},
        "attributes": {"main_material": {"value": "acrylic", "raw_value": "acrylic"}},
        "media_assets": assets or [],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": product_type,
            "product_key": product_key,
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": styles or [],
        },
    }
    if hero_version_sets is not None:
        product["hero_version_sets"] = hero_version_sets
    if extra:
        product.update(extra)

    structure_styles: list[dict] = []
    for style in product["catalog_model"]["styles"]:
        structure_variants: list[dict] = []
        for color in style.get("colors", []):
            sizes = color.get("sizes") or []
            if sizes:
                for size in sizes:
                    structure_variants.append({
                        "variant_key": size["variant_key"],
                        "variant_label": size.get("size_label") or size["variant_key"],
                        "hero_asset_keys": size.get("hero_asset_keys", []),
                        "detail_asset_keys": size.get("detail_asset_keys", []),
                        "size_chart_asset_keys": size.get("size_chart_asset_keys", []),
                        "sort_order": size.get("sort_order", 0),
                    })
            else:
                structure_variants.append({
                    "variant_key": f"{color['color_key']}-default",
                    "variant_label": color.get("color_label") or color["color_key"],
                    "hero_asset_keys": color.get("hero_asset_keys", []),
                    "detail_asset_keys": color.get("detail_asset_keys", []),
                    "size_chart_asset_keys": color.get("size_chart_asset_keys", []),
                    "sort_order": 0,
                })
        structure_styles.append({
            "style_key": style["style_key"],
            "style_label": style.get("style_label") or style["style_key"],
            "sort_order": style.get("sort_order", 0),
            "variants": structure_variants,
        })
    product["catalog_structure"] = {
        "schema_version": "1",
        "mapping_status": "ready",
        "category_key": product_type,
        "product_key": product_key,
        "styles": structure_styles,
        "listing_level_asset_keys": [],
    }
    return product


def _standard_style_product(tmp_path: Path, **kwargs) -> dict:
    """Two styles; style-1/negro has hero+detail+size_chart, style-2/rojo hero."""
    assets = [
        _media(tmp_path, "s1-negro-hero.jpg", asset_key="a-hero",
               sub_role="hero", sort_order=1),
        _media(tmp_path, "s1-negro-detail.jpg", asset_key="a-detail",
               sub_role="detail", sort_order=2),
        _media(tmp_path, "s1-negro-chart.jpg", asset_key="a-chart",
               sub_role="size_chart", sort_order=3),
        _media(tmp_path, "s2-rojo-hero.jpg", asset_key="b-hero",
               sub_role="hero", sort_order=1),
    ]
    styles = [
        {
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"},
                    "sort_order": 1,
                    "hero_asset_keys": ["a-hero"],
                    "detail_asset_keys": ["a-detail"],
                    "size_chart_asset_keys": ["a-chart"],
                }],
            }],
        },
        {
            "style_key": "style-2", "style_label": "Style 2", "sort_order": 2,
            "colors": [{
                "color_key": "rojo", "color_label": "Rojo", "sort_order": 1,
                "sizes": [{
                    "size_key": "rojo", "variant_key": "rojo",
                    "size_label": "Única", "axes": {"color": "Rojo"},
                    "sort_order": 1,
                    "hero_asset_keys": ["b-hero"],
                    "detail_asset_keys": [],
                    "size_chart_asset_keys": [],
                }],
            }],
        },
    ]
    overrides = {"styles": styles, "assets": assets}
    overrides.update(kwargs)
    return _make_product(tmp_path, **overrides)


def _make_app(tmp_path: Path, product: dict):
    product_dir = tmp_path / "state" / "products" / product["product_key"]
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "product.json").write_text(json.dumps(product), encoding="utf-8")
    return create_app(AppConfig(workspace_dir=tmp_path))


def _init_inventory(app, product_key: str = PRODUCT_KEY) -> None:
    report = app.state.inventory_service.reconcile(product_key, apply=True)
    assert not report.blocking


def _adjust(
    app,
    product_key: str = PRODUCT_KEY,
    style_key: str = "style-1",
    variant_key: str = "negro",
    delta: int = 1,
    idempotency_key: str = "idem-1",
    expected_revision: int = 1,
) -> None:
    result = app.state.inventory_service.adjust(
        product_key,
        style_key,
        variant_key,
        delta,
        "increase",
        "purchase_receipt",
        note="restock",
        actor="test-user",
        idempotency_key=idempotency_key,
        expected_revision=expected_revision,
    )
    assert result.movement.quantity_after == delta


def _render(tmp_path: Path, product: dict) -> str:
    app = _make_app(tmp_path, product)
    response = TestClient(app).get(f"/products/{product['product_key']}")
    assert response.status_code == 200, response.text
    return response.text


# ── HTML 解析助手（仅用于本测试生成的页面） ──────────────────────────────


class _ZoneText(HTMLParser):
    """Extract the inner text of the first element matching class/id."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self, *, class_name: str | None = None, id_: str | None = None):
        super().__init__()
        self.class_name = class_name
        self.id_ = id_
        self._capturing = False
        self._depth = 0
        self._parts: list[str] = []

    def _matches(self, attrs: list[tuple[str, str | None]]) -> bool:
        attrs = dict(attrs)
        if self.id_ is not None and attrs.get("id") != self.id_:
            return False
        if self.class_name is not None:
            classes = (attrs.get("class") or "").split()
            if self.class_name not in classes:
                return False
        return True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._capturing:
            if tag not in self.VOID:
                self._depth += 1
            return
        if self._matches(attrs):
            self._capturing = True
            self._depth = 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._capturing and self._matches(attrs):
            self._capturing = True
            self._depth = 1

    def handle_endtag(self, tag: str) -> None:
        if self._capturing:
            self._depth -= 1
            if self._depth <= 0:
                self._capturing = False

    def handle_data(self, data: str) -> None:
        if self._capturing:
            self._parts.append(data)

    @property
    def text(self) -> str:
        return " ".join(" ".join(self._parts).split())


def _zone_text(html: str, *, class_name: str | None = None, id_: str | None = None) -> str:
    parser = _ZoneText(class_name=class_name, id_=id_)
    parser.feed(html)
    return parser.text


def _panel_fragment(html: str, panel: str) -> str:
    match = re.search(
        rf'<section role="tabpanel"[^>]*data-product-panel="{re.escape(panel)}"[^>]*>(.*?)</section>',
        html,
        re.DOTALL,
    )
    assert match, f"panel {panel} not found"
    return match.group(1)


def _strip_tags(fragment: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", fragment).split())


class _ControlsCollector(HTMLParser):
    """Collect buttons / forms / inputs from a fragment."""

    def __init__(self):
        super().__init__()
        self.buttons: list[str] = []
        self.forms: list[dict] = []
        self.inputs: list[dict] = []
        self._in_button = 0
        self._button_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs = dict(attrs)
        if tag == "form":
            self.forms.append(attrs)
        elif tag == "input":
            self.inputs.append(attrs)
        elif tag == "button":
            self._in_button += 1
            self._button_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "button" and self._in_button:
            self._in_button -= 1
            if self._in_button == 0:
                self.buttons.append(" ".join(" ".join(self._button_parts).split()))

    def handle_data(self, data: str) -> None:
        if self._in_button:
            self._button_parts.append(data)


def _controls(fragment: str) -> _ControlsCollector:
    collector = _ControlsCollector()
    collector.feed(fragment)
    return collector


def _matching_div_end(html: str, open_index: int) -> int:
    """Return the index just past the </div> matching the <div at open_index."""
    depth = 0
    pos = open_index
    pattern = re.compile(r"<div\b|</div>")
    while True:
        match = pattern.search(html, pos)
        assert match, "unbalanced <div> in rendered html"
        if match.group(0) == "<div":
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                return match.end()
        pos = match.end()


def _select_options(fragment: str, filter_name: str) -> list[tuple[str, str]]:
    """Return (value, text) pairs for one gallery filter select."""
    match = re.search(
        rf'<select[^>]*data-gallery-filter="{filter_name}"[^>]*>(.*?)</select>',
        fragment,
        re.DOTALL,
    )
    assert match, f"gallery select {filter_name!r} not found"
    return re.findall(
        r'<option value="([^"]*)"[^>]*>(.*?)</option>',
        match.group(1),
        re.DOTALL,
    )


# ── 六区导航与中文 IA ────────────────────────────────────────────────────


def test_six_zone_tabs_fixed_order_chinese_labels_and_default_panel(
    tmp_path: Path,
) -> None:
    html = _render(tmp_path, _standard_style_product(tmp_path))

    tab_pattern = re.compile(
        r'<button type="button" role="tab" id="tab-(?P<id>[\w-]+)" '
        r'data-product-tab="(?P<tab>[\w-]+)" '
        r'aria-controls="(?P<panel>[\w-]+)" '
        r'aria-selected="(?P<selected>true|false)"(?P<rest>[^>]*)>'
        r'(?P<label>[^<]+)</button>'
    )
    tabs = list(tab_pattern.finditer(html))
    assert len(tabs) == 6

    ordered = [(tab.group("tab"), tab.group("label")) for tab in tabs]
    assert ordered == TAB_ORDER

    for tab, (expected_tab, expected_label) in zip(tabs, TAB_ORDER, strict=True):
        assert tab.group("id") == expected_tab
        assert tab.group("panel") == f"panel-{expected_tab}"
        assert tab.group("label") == expected_label
        is_default = expected_tab == "product-data"
        assert tab.group("selected") == ("true" if is_default else "false")
        if is_default:
            assert tab.group("rest") == ""
        else:
            assert "tabindex=\"-1\"" in tab.group("rest")

    panel_pattern = re.compile(
        r'<section role="tabpanel" class="product-section-panel" '
        r'data-product-panel="(?P<panel>[\w-]+)" '
        r'id="panel-(?P<id>[\w-]+)" '
        r'aria-labelledby="tab-(?P<tabid>[\w-]+)"(?P<rest>[^>]*)>'
    )
    panels = list(panel_pattern.finditer(html))
    assert [panel.group("panel") for panel in panels] == [
        item[0] for item in TAB_ORDER
    ]
    for panel in panels:
        assert panel.group("id") == panel.group("panel")
        assert panel.group("tabid") == panel.group("panel")
        if panel.group("panel") == "product-data":
            assert "hidden" not in panel.group("rest")
        else:
            assert "hidden" in panel.group("rest")

    assert 'data-product-tabs' in html
    assert 'role="tablist"' in html
    assert 'aria-label="商品详情分区"' in html


def test_keyboard_and_refresh_wiring_present(tmp_path: Path) -> None:
    html = _render(tmp_path, _standard_style_product(tmp_path))

    # 页面只通过外部 defer 脚本引用行为层，不把 JS 源码嵌入渲染 HTML
    script_tag = '<script defer src="/static/product_detail.js?v=20260902-task11"></script>'
    assert script_tag in html
    assert html.count("<script") == 1
    assert html.count("</script>") == 1

    # scripts block 位于 .product-detail-page 之外（内容区内不得有脚本）
    page_open = html.index('<div class="detail-layout product-detail-page"')
    page_close = _matching_div_end(html, page_open)
    page_fragment = html[page_open:page_close]
    assert "<script" not in page_fragment
    assert "product_detail.js" not in page_fragment
    assert "ArrowRight" not in page_fragment

    # 键盘导航 / 刷新保持 / 初始化行为协议由静态 product_detail.js 提供
    js_path = (
        Path(__file__).resolve().parent.parent
        / "src" / "product_core_app" / "web" / "static" / "product_detail.js"
    )
    js_source = js_path.read_text(encoding="utf-8")
    for token in (
        "ArrowRight",
        "ArrowLeft",
        "'Home'",
        "'End'",
        "sessionStorage",
        "initSectionTabs",
        "initProductDetailUI",
        "__productDetailUIInitialized",
        "DOMContentLoaded",
        "data-gallery-filter",
        "data-gallery-empty",
        "data-gallery",
    ):
        assert token in js_source


# ── 身份栏与库存未初始化 ─────────────────────────────────────────────────


def test_identity_bar_shows_safe_fields_and_uninitialized_inventory(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(
        tmp_path,
        title="Chal negro",
        product_type="shawl",
        status="active",
    )
    html = _render(tmp_path, product)
    identity = _zone_text(html, class_name="product-identity-bar")

    assert "Chal negro" in identity
    assert "状态" in identity and "active" in identity
    assert "类型" in identity and "shawl" in identity
    assert "款式数" in identity and "2" in identity
    assert "变体数" in identity and "2" in identity
    assert "素材数" in identity and "4" in identity
    assert "库存总数" in identity
    assert "未初始化" in identity
    assert not re.search(r"库存总数\s*\d", identity)
    assert "仅后台识别" in identity
    assert "后台管理封面" in identity
    assert "/api/media-file?path=" in html


def test_identity_shows_initialized_inventory_total(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    _adjust(app, delta=7, idempotency_key="adj-1", expected_revision=1)

    response = TestClient(app).get(f"/products/{PRODUCT_KEY}")
    assert response.status_code == 200
    identity = _zone_text(response.text, class_name="product-identity-bar")
    assert "未初始化" not in identity
    assert re.search(r"库存总数\s*7", identity)


# ── 商品资料 Gallery 只读 ────────────────────────────────────────────────


def test_gallery_is_read_only_and_shows_card_fields(tmp_path: Path) -> None:
    html = _render(tmp_path, _standard_style_product(tmp_path))
    product_data = _panel_fragment(html, "product-data")

    assert "商品素材库" in product_data
    assert "当前商品图片" not in html

    cards = re.findall(r'<li class="gallery-card" data-gallery-card(?P<body>.*?)</li>', product_data, re.DOTALL)
    assert len(cards) == 4

    card_texts = [_strip_tags(card) for card in cards]
    assert "主图" in card_texts[0]
    assert "Style 1" in card_texts[0]
    assert "Negro · Única" in card_texts[0]
    assert "主图版本引用：0" in card_texts[0]
    assert "后台管理封面" in card_texts[0]
    assert "详情图" in card_texts[1]
    assert "尺码图" in card_texts[2]
    assert "Style 2" in card_texts[3]
    assert "Rojo · Única" in card_texts[3]
    assert "后台管理封面" not in card_texts[3]

    for card in cards:
        assert 'data-gallery-open' in card
        assert '<button type="button" class="gallery-open" data-gallery-open>查看大图</button>' in card
        assert '<dialog class="gallery-dialog" data-gallery-dialog>' in card
        assert 'class="gallery-thumbnail"' in card
        assert "/api/media-file?path=" in card

    # 只读约束：商品资料区没有任何写控件
    controls = _controls(product_data)
    assert set(controls.buttons) == {"查看大图", "关闭"}
    assert controls.inputs == []
    for form in controls.forms:
        assert form.get("method") == "dialog"
        assert "action" not in form
    assert "/api/products/" not in product_data


def test_gallery_filters_available(tmp_path: Path) -> None:
    html = _render(tmp_path, _standard_style_product(tmp_path))
    product_data = _panel_fragment(html, "product-data")

    # Gallery 顶层容器有稳定 data-gallery 根，同时保留 data-gallery-filters
    assert '<div class="gallery-panel" data-gallery>' in product_data
    assert 'data-gallery-filters' in product_data
    assert 'data-gallery-filter="role"' in product_data
    assert 'data-gallery-filter="style"' in product_data
    assert 'data-gallery-filter="variant"' in product_data
    for label in ("全部素材", "主图素材", "详情素材", "尺码图", "其他素材",
                  "全部款式", "全部变体"):
        assert label in product_data
    for aria in ("按用途筛选素材", "按款式筛选素材", "按变体筛选素材"):
        assert f'aria-label="{aria}"' in product_data

    # role 覆盖 read model 可能的 hero/detail/size_chart/other（含 listing）
    role_options = _select_options(product_data, "role")
    assert [value for value, _ in role_options] == [
        "", "hero", "detail", "size_chart", "other", "listing",
    ]
    assert ("size_chart", "尺码图") in role_options

    # style / variant 由 model.gallery 的 label 生成：去重、确定顺序、转义
    style_options = _select_options(product_data, "style")
    assert style_options == [
        ("", "全部款式"),
        ("Style 1", "Style 1"),
        ("Style 2", "Style 2"),
    ]
    variant_options = _select_options(product_data, "variant")
    assert variant_options == [
        ("", "全部变体"),
        ("Negro · Única", "Negro · Única"),
        ("Rojo · Única", "Rojo · Única"),
    ]


def test_gallery_dialog_shows_metadata(tmp_path: Path) -> None:
    html = _render(tmp_path, _standard_style_product(tmp_path))
    product_data = _panel_fragment(html, "product-data")
    dialogs = re.findall(r"<dialog class=\"gallery-dialog\" data-gallery-dialog>(.*?)</dialog>", product_data, re.DOTALL)
    assert len(dialogs) == 4
    first = _strip_tags(dialogs[0])
    assert "用途" in first and "主图" in first
    assert "款式" in first and "Style 1" in first
    assert "变体" in first and "Negro · Única" in first
    assert "主图版本引用" in first and "0" in first
    assert "后台管理封面" in first and "仅后台识别" in first


def test_gallery_hero_version_refs_rendered(tmp_path: Path) -> None:
    a_current = _media(tmp_path, "a-current.jpg", asset_key="a-current",
                       sub_role="hero", sort_order=1)
    b_current = _media(tmp_path, "b-current.jpg", asset_key="b-current",
                       sub_role="hero", sort_order=1)
    a_stale = _media(tmp_path, "a-stale.jpg", asset_key="a-stale",
                     sub_role="hero", sort_order=1)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [
                {
                    "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                    "sizes": [{
                        "size_key": "negro", "variant_key": "negro",
                        "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                        "hero_asset_keys": ["a-current"],
                        "detail_asset_keys": [], "size_chart_asset_keys": [],
                    }],
                },
                {
                    "color_key": "rojo", "color_label": "Rojo", "sort_order": 2,
                    "sizes": [{
                        "size_key": "rojo", "variant_key": "rojo",
                        "size_label": "Única", "axes": {"color": "Rojo"}, "sort_order": 1,
                        "hero_asset_keys": ["b-current"],
                        "detail_asset_keys": [], "size_chart_asset_keys": [],
                    }],
                },
            ],
        }],
        assets=[a_current, b_current, a_stale],
        hero_version_sets={
            "schema_version": "1",
            "active_version_id": "hvs-active",
            "versions": [
                {
                    "version_id": "hvs-active", "name": "Current", "status": "active",
                    "created_at": "2026-07-07T00:00:00+00:00",
                    "updated_at": "2026-07-07T00:00:00+00:00",
                    "variant_assets": [
                        {"style_key": "style-1", "variant_key": "negro", "asset_key": "a-current"},
                        {"style_key": "style-1", "variant_key": "rojo", "asset_key": "b-current"},
                    ],
                },
                {
                    "version_id": "hvs-old", "name": "Before blue", "status": "inactive",
                    "created_at": "2026-07-06T00:00:00+00:00",
                    "updated_at": "2026-07-06T00:00:00+00:00",
                    "variant_assets": [
                        {"style_key": "style-1", "variant_key": "negro", "asset_key": "a-stale"},
                    ],
                },
            ],
        },
    )
    html = _render(tmp_path, product)
    product_data = _panel_fragment(html, "product-data")
    cards = re.findall(r'<li class="gallery-card" data-gallery-card(?P<body>.*?)</li>', product_data, re.DOTALL)
    assert len(cards) == 3
    card_texts = [_strip_tags(card) for card in cards]
    assert "主图版本引用：1" in card_texts[0]
    assert "主图版本引用：1" in card_texts[1]
    assert "主图版本引用：1" in card_texts[2]
    assert "后台管理封面" in card_texts[0]


# ── 商品原文保留 ──────────────────────────────────────────────────────────


def test_original_language_preserved(tmp_path: Path) -> None:
    product = _standard_style_product(
        tmp_path,
        title="Chal negro",
        product_type="shawl",
        extra={"localized_texts": {
            "title": {"es-CL": "Chal negro"},
            "short_description": {"es-CL": "Chal suave de lana."},
        }},
    )
    html = _render(tmp_path, product)
    identity = _zone_text(html, class_name="product-identity-bar")
    product_data = _panel_fragment(html, "product-data")
    attributes_panel = _panel_fragment(html, "attributes")

    assert "Chal negro" in identity
    assert "shawl" in identity
    assert "Chal suave de lana." in product_data
    assert "Style 1" in product_data and "Style 2" in product_data
    assert "Negro · Única" in product_data and "Rojo · Única" in product_data
    assert "main_material" in attributes_panel
    assert "acrylic" in attributes_panel
    assert "商品标题" in product_data
    assert "描述摘要" in product_data


# ── 字段隔离与职责分区 ───────────────────────────────────────────────────


def test_ordinary_zones_never_expose_internal_fields(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    html = _render(tmp_path, product)

    identity = _zone_text(html, class_name="product-identity-bar")
    product_data = _panel_fragment(html, "product-data")
    gallery_text = _zone_text(html, class_name="gallery-panel")
    zones = (identity, _strip_tags(product_data), gallery_text)

    for zone in zones:
        assert "p1" not in zone
        assert "source_path" not in zone
        assert "product.json" not in zone
        assert ".sqlite" not in zone
        for asset in product["media_assets"]:
            assert asset["asset_key"] not in zone

    # 原始 source_path（未编码）与内部键不得以任何形式出现在页面中；
    # Gallery 只携带经过 media 路由的安全 URL。
    for asset in product["media_assets"]:
        assert asset["source_path"] not in html
        assert f'"{asset["asset_key"]}"' not in html
    assert "source_path" not in html
    assert "inventory.sqlite3" not in html
    assert "inventory_db" not in html


def test_internal_fields_only_inside_diagnostics(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    html = _render(tmp_path, product)

    diagnostics = _panel_fragment(html, "diagnostics")
    attributes = _panel_fragment(html, "attributes")
    inventory = _panel_fragment(html, "inventory")
    hero_versions = _panel_fragment(html, "hero-versions")
    detail_media = _panel_fragment(html, "detail-media")
    product_data = _panel_fragment(html, "product-data")

    assert "p1" in _strip_tags(diagnostics)
    assert "product.json" in _strip_tags(diagnostics)

    for fragment in (product_data, attributes, inventory, hero_versions, detail_media):
        text = _strip_tags(fragment)
        assert "p1" not in text
        assert "product.json" not in text
        assert ".sqlite" not in text

    # 职责隔离：属性值只出现在属性区，诊断内部键只出现在诊断区
    assert "main_material" in _strip_tags(attributes)
    assert "main_material" not in _strip_tags(product_data)
    assert "acrylic" in _strip_tags(attributes)
    assert "acrylic" not in _strip_tags(product_data)


def test_old_media_write_features_repositioned_out_of_product_data(
    tmp_path: Path,
) -> None:
    html = _render(tmp_path, _standard_style_product(tmp_path))

    # 六个职责区独立存在
    panels = ("product-data", "inventory", "hero-versions",
              "detail-media", "attributes", "diagnostics")
    for panel in panels:
        assert f'data-product-panel="{panel}"' in html

    # 页面不引用任何 media 写接口（旧四区写功能已从主模板移除，
    # 将在 Task 12/13 归位到库存、主图版本与详情图分区）
    # base.html 仍携带旧 CSS/JS，因此检查范围限定在六个职责区片段。
    zones_html = "".join(_panel_fragment(html, panel) for panel in panels)
    for fragment in (
        "/api/products/p1/media/",
        "hero-versions/create",
        "/activate",
        "/archive",
        "/rename",
        "Add Detail",
        'type="file"',
        "Activate all variants",
    ):
        assert fragment not in zones_html

    # 占位分区为中文且明确职责边界
    hero = _strip_tags(_panel_fragment(html, "hero-versions"))
    detail = _strip_tags(_panel_fragment(html, "detail-media"))
    assert "主图版本" in hero and "激活" in hero  # 说明文字提及职责，非控件
    assert "详情图" in detail


# ── 模板卫生与静态脚本引用 ──────────────────────────────────────────────


def test_templates_declare_no_inline_script_style_or_onclick(tmp_path: Path) -> None:
    templates_dir = (
        Path(__file__).resolve().parent.parent
        / "src" / "product_core_app" / "web" / "templates"
    )
    files = [
        templates_dir / "product_detail.html",
        templates_dir / "product_detail" / "_product_identity.html",
        templates_dir / "product_detail" / "_product_data.html",
    ]
    for path in files:
        source = path.read_text(encoding="utf-8")
        assert "onclick" not in source
        assert " style=" not in source
        expected_script_tags = 1 if path.name == "product_detail.html" else 0
        assert source.count("<script") == expected_script_tags
        assert source.count("</script>") == expected_script_tags

    main = (templates_dir / "product_detail.html").read_text(encoding="utf-8")
    assert 'defer src="/static/product_detail.js?v=' in main
    assert main.rstrip().endswith(
        '{% block scripts %}<script defer src="/static/product_detail.js?v=20260902-task11"></script>{% endblock %}'
    )

    html = _render(tmp_path, _standard_style_product(tmp_path))
    assert '<script defer src="/static/product_detail.js?v=20260902-task11"></script>' in html


# ── 不变式：product.json 不变、无库存副作用 ──────────────────────────────


def test_product_json_unchanged_and_no_inventory_side_effects(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    product_json = tmp_path / "state" / "products" / "p1" / "product.json"
    before = _sha256(product_json)

    response = TestClient(app).get(f"/products/{PRODUCT_KEY}")
    assert response.status_code == 200
    response2 = TestClient(app).get(f"/products/{PRODUCT_KEY}")
    assert response2.status_code == 200

    after = _sha256(product_json)
    assert before == after
    inventory_dir = tmp_path / "state" / "inventory"
    assert not inventory_dir.exists()
    for name in ("inventory.sqlite3", "inventory.sqlite3-wal",
                 "inventory.sqlite3-shm", "inventory.lock"):
        assert not (inventory_dir / name).exists()


def test_inventory_zone_shows_uninitialized_status_not_zero(tmp_path: Path) -> None:
    html = _render(tmp_path, _standard_style_product(tmp_path))
    inventory_fragment = _panel_fragment(html, "inventory")
    assert "库存管理" in _strip_tags(inventory_fragment)
    assert "库存尚未初始化" in _strip_tags(inventory_fragment)
    assert not re.search(r"库存总数\s*0\b", _strip_tags(inventory_fragment))


# ── 共享页壳中文契约（Task 11 收紧） ─────────────────────────────────────


def test_detail_page_shell_zh_cn_root_lang_and_shared_header(
    tmp_path: Path,
) -> None:
    """详情页 HTML 根语言为 zh-CN，共享可见页头为“商品库”。"""
    html = _render(tmp_path, _standard_style_product(tmp_path))

    root_lang = re.search(r'<html\b[^>]*\blang="([^"]+)"', html)
    assert root_lang is not None, "html 根节点缺少 lang 属性"
    assert root_lang.group(1) == "zh-CN"

    header_match = re.search(r"<header>(.*?)</header>", html, re.DOTALL)
    assert header_match, "未找到共享页头 <header>"
    header_text = _strip_tags(header_match.group(1))
    assert "商品库" in header_text
    assert "Product Browser" not in header_text
