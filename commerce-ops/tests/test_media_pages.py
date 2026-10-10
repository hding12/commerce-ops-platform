"""S4-03A 商品图片管理页壳低层定向测试（路由 / 中文 IA / DOM 合同 / 只读约束）。

范围与边界：

- 只测试 ``commerce_ops.web.pages.media`` 渲染层 + 随包静态资源，**不依赖媒体
  API / Application Service / Repository**（它们由组合装配阶段注册与提供）。
- 由于 ``app.py`` 不允许修改，本测试在 ``create_app`` 之后**自行挂载** media 页面
  router（等价于后续组合任务的注册），并复用正式安全中间件与中文模板。
- 覆盖：四个任务区路由与 gallery 重定向、非法 product_key/section 安全 404、
  中文分组 IA（商品详情 / 库存 / 图片真实链接，无占位项）、固定 DOM 合同、
  Gallery 无写控件、详情区无上下箭头、大图查看器只读、Viewer 角色只读说明、
  本地 CSS 引用与无外部 URL。
- 只做 HTML 层断言，**不测试 JS 行为**（行为由后续 S4-03 图片功能任务承载）。
- 测试在 TestClient（ASGI 进程内）上运行，不访问网络、不读取/写入正式运行态。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.pages import inventory as inventory_pages
from commerce_ops.web.pages import media as media_pages

SECRET = "s4-03a-media-pages-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "dana": Role.ADMIN,
}

KEY = "calzas-rojas"

# 固定 DOM 合同：每个 id 在页面壳中恰好出现一次（未实现区以 hidden 内联存在）。
CONTRACT_IDS = (
    # 根
    "media-workspace",
    # 身份栏 / 状态
    "product-identity", "product-cover", "product-name", "product-meta",
    "product-stats", "media-alert", "media-live-status",
    # 四个任务区
    "panel-gallery", "panel-detail", "panel-hero", "panel-diagnostics",
    # 素材库
    "gallery-summary", "gallery-filters", "gallery-grid",
    # 详情图
    "detail-style-select", "detail-variant-list", "detail-actions",
    "detail-add-input", "detail-apply-all", "detail-list",
    # 主图版本
    "hero-summary", "hero-create", "hero-list", "hero-editor",
    # 诊断
    "diagnostic-summary", "diagnostic-list",
)

SECTIONS: tuple[str, ...] = media_pages.MEDIA_SECTIONS
SECTION_PANEL = {
    "gallery": "panel-gallery",
    "detail": "panel-detail",
    "hero": "panel-hero",
    "diagnostics": "panel-diagnostics",
}
SECTION_TITLE = {
    "gallery": "素材库",
    "detail": "详情图",
    "hero": "主图版本",
    "diagnostics": "诊断",
}

_PANEL_RE = re.compile(r'<section id="panel-([a-z]+)".*?</section>', re.DOTALL)


def _resolver() -> FixedUserAccessResolver:
    return FixedUserAccessResolver(dict(USERS))


class _StubCatalog:
    """仅用于注册真实商品目录页面路由的占位服务（本文件不调用其查询）。

    图片页测试只验证页面壳；商品资料 / 款式与变体入口的“真实可用路由”判定来自
    ``create_app`` 实际注册的 ``/products/{product_key}``，因此需要注入一个满足
    ``CatalogQueryProtocol`` 形状的对象（方法被调用即失败，防止意外访问存储）。
    """

    def list_products(self, context: object) -> object:
        raise AssertionError("media 页面测试不应调用商品目录查询")

    def get_product(self, product_key: object, context: object) -> object:
        raise AssertionError("media 页面测试不应调用商品目录查询")


def build_app(**overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "resolve_user_role": _resolver(),
        "csrf_secret": SECRET,
        "trusted_proxy_hosts": {"testclient", "127.0.0.1"},
        "allowed_hosts": {"testserver"},
        "product_catalog": _StubCatalog(),
    }
    kwargs.update(overrides)
    app = create_app(**kwargs)
    # 等价于组合任务：挂载图片页与库存页路由（两者互为真实跨区入口），
    # 并按 ``create_app`` 同一语义声明已装配页面组。
    app.include_router(media_pages.router)
    app.include_router(inventory_pages.router)
    app.state.media_pages_enabled = True
    app.state.inventory_pages_enabled = True
    return app


def client_for(app: Any, user: str | None, *, follow_redirects: bool = True) -> TestClient:
    headers = {} if user is None else {X_AUTHENTICATED_USER: user}
    return TestClient(app, headers=headers, follow_redirects=follow_redirects)


def panel_open_tag(frag: str) -> str:
    """任务区 section 的起始标签（hidden 只可能出现在该标签上）。"""
    return frag[: frag.index(">") + 1]


def media_url(section: str | None = None, key: str = KEY) -> str:
    if section is None:
        return f"/products/{key}/media"
    return f"/products/{key}/media/{section}"


def panels_of(text: str) -> dict[str, str]:
    return {m.group(1): m.group(0) for m in _PANEL_RE.finditer(text)}


def nav_of(text: str) -> str:
    start = text.index('<nav class="side-nav"')
    end = text.index("</nav>", start)
    return text[start:end]


def _no_external_resources(text: str) -> None:
    low = text.lower()
    assert "http://" not in low and "https://" not in low
    assert 'src="//' not in text and 'href="//' not in text
    assert "cdn" not in low


def _module_script_sources(text: str) -> list[str]:
    """返回页面声明的 ES module src，保留 query 供静态缓存版本使用。"""
    return re.findall(
        r'<script\s+type="module"\s+src="([^"]+)"></script>',
        text,
    )


def _assert_local_module_path(text: str, filename: str) -> list[str]:
    """按 URL path 校验指定模块是本地资源，允许 query cache version。"""
    expected_path = f"/static/js/{filename}"
    sources = _module_script_sources(text)
    matches: list[str] = []
    for source in sources:
        parsed = urlsplit(source)
        assert parsed.scheme == "" and parsed.netloc == ""
        if parsed.path == expected_path:
            matches.append(source)
    assert len(matches) == 1
    return matches


# ---------------------------------------------------------------------------
# 路由：gallery 重定向 + 四区页壳
# ---------------------------------------------------------------------------


def test_media_root_redirects_to_gallery() -> None:
    app = build_app()
    with client_for(app, "bob", follow_redirects=False) as client:
        resp = client.get(media_url(None))
        assert resp.status_code == 307
        assert resp.headers["location"] == f"/products/{KEY}/media/gallery"


def test_media_sections_render_shell_only_current_visible() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        for section in SECTIONS:
            page = client.get(media_url(section))
            assert page.status_code == 200
            assert "text/html" in page.headers["content-type"]
            text = page.text
            assert 'lang="zh-CN"' in text
            # 四个任务区都内联在 DOM；仅当前 section 可见并带 aria-current
            panels = panels_of(text)
            assert sorted(panels) == sorted(SECTIONS)
            for sec in SECTIONS:
                frag = panels[sec]
                tag = panel_open_tag(frag)
                if sec == section:
                    assert " hidden" not in tag
                    assert 'aria-current="page"' in tag
                else:
                    assert " hidden" in tag
                    assert 'aria-current="page"' not in tag
            assert SECTION_TITLE[section] in panels[section]


def test_media_fixed_dom_contract_ids_single_occurrence() -> None:
    """固定 DOM 合同：所有 id 在每个任务区页壳中恰好出现一次。"""
    app = build_app()
    with client_for(app, "bob") as client:
        for section in SECTIONS:
            text = client.get(media_url(section)).text
            for ident in CONTRACT_IDS:
                assert text.count(f'id="{ident}"') == 1, (
                    f"section={section} id={ident} 应恰好出现一次"
                )


def test_media_data_attrs_echo_key_and_section_only() -> None:
    """模板只透出 data-product-key / data-section，不读取或输出业务数据。"""
    app = build_app()
    with client_for(app, "bob") as client:
        for section in SECTIONS:
            text = client.get(media_url(section)).text
            assert text.count('data-product-key="calzas-rojas"') == 1
            # data-section 出现两处：工作区根 + 对应任务区 section（其余区为其它值）
            assert text.count(f'data-section="{section}"') == 2
            # 页面壳不渲染任何业务快照/内部路径字段
            for leaked in ("product.json", "revision_id", "media-manifest", "data-root"):
                assert leaked not in text


# ---------------------------------------------------------------------------
# 安全 404：非法 product_key / section，不回显输入
# ---------------------------------------------------------------------------


def test_media_invalid_section_safe_404_no_echo() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        for bad in ("bogus", "GALLERY", "Hero"):
            resp = client.get(media_url(bad))
            assert resp.status_code == 404
            err = resp.json()["error"]
            assert err["code"] == "not_found"
            assert bad not in resp.text  # 不回显输入段


def test_media_invalid_product_key_safe_404_no_echo() -> None:
    """非法 product_key（空格/前导点/非 ASCII/编码斜杠）一律安全 404。"""
    app = build_app()
    bad_paths = (
        "/products/a%20b/media/gallery",   # 含空格
        "/products/.hidden/media/gallery",  # 前导点
        "/products/%E5%95%86%E5%93%81/media/gallery",  # 非 ASCII
        "/products/a%2Fb/media/gallery",   # 编码斜杠（路由不匹配）
    )
    with client_for(app, "bob") as client:
        for path in bad_paths:
            resp = client.get(path)
            assert resp.status_code == 404
            assert resp.json()["error"]["code"] == "not_found"
            # 稳定错误包不回显路径输入
            assert "not_found" in resp.text
            assert resp.text.count("not_found") == 1


# ---------------------------------------------------------------------------
# 中文分组 IA（商品 / 图片 / 运营 / 记录）
# ---------------------------------------------------------------------------


def test_media_zh_ia_groups_real_links_and_no_placeholders() -> None:
    app = build_app()
    # This navigation assertion exercises the product route with its optional
    # packaging service assembled, matching the production app composition.
    app.state.sales_packaging = object()
    with client_for(app, "bob") as client:
        text = client.get(media_url("gallery")).text
        nav = nav_of(text)
        for group in ("商品", "图片", "运营", "记录"):
            assert group in nav
        # 图片分区导航顺序固定：主图版本 → 详情图 → 素材库
        image_group = nav[nav.index("图片"):]
        positions = [image_group.index(SECTION_TITLE[sec])
                     for sec in ("hero", "detail", "gallery")]
        assert positions == sorted(positions), image_group
        # 四个已实现分区是真实链接（保留 product_key）
        for section in SECTIONS:
            assert nav.count(f'href="/products/{KEY}/media/{section}"') == 1
            assert SECTION_TITLE[section] in nav
        # 已存在的商品详情路由与库存路由以真实链接呈现（现有锚点接通）
        assert nav.count(f'href="/products/{KEY}"') == 1
        assert nav.count(f'href="/products/{KEY}/styles"') == 1
        assert nav.count(f'href="/products/{KEY}/inventory"') == 1
        assert "商品资料" in nav and "款式与变体" in nav and "库存与分配" in nav
        assert nav.count(f'href="/products/{KEY}/sales-packaging"') == 1
        assert "销售包装" in nav
        # 无功能的占位项已移除：不渲染后续开放 / 禁用占位
        assert "后续开放" not in nav
        assert "aria-disabled" not in nav
        for dropped in ("商品属性", "渠道上架", "版本记录"):
            assert dropped not in nav
        # 面包屑可返回商品列表与商品资料
        crumb_start = text.index('<nav class="crumb"')
        crumb = text[crumb_start: text.index("</nav>", crumb_start)]
        assert f'href="/products"' in crumb
        assert f'href="/products/{KEY}"' in crumb
        # 不使用旧术语「当前商品图片」
        assert "当前商品图片" not in text
        _no_external_resources(text)


def test_media_active_nav_and_panel_aria_current() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        for section in SECTIONS:
            text = client.get(media_url(section)).text
            nav = nav_of(text)
            # 侧栏中仅当前分区链接带 aria-current="page"
            assert nav.count('aria-current="page"') == 1
            for sec in SECTIONS:
                href = f'href="/products/{KEY}/media/{sec}"'
                start = nav.index(href)
                anchor = nav[start: nav.index("</a>", start)]
                if sec == section:
                    assert 'aria-current="page"' in anchor
                else:
                    assert 'aria-current="page"' not in anchor
            # 当前任务区 section 亦带 aria-current，其它区没有
            for sec in SECTIONS:
                frag = panels_of(text)[sec]
                if sec == section:
                    assert 'aria-current="page"' in frag
                else:
                    assert 'aria-current="page"' not in frag


# ---------------------------------------------------------------------------
# 身份栏骨架与四区内容约束
# ---------------------------------------------------------------------------


def test_media_identity_bar_skeleton_no_fabricated_facts() -> None:
    """身份头四区共用：与商品详情 / 库存页同一层级，骨架明确处于载入中，
    不伪造商品名称/状态/统计事实。"""
    app = build_app()
    with client_for(app, "bob") as client:
        for section in SECTIONS:
            text = client.get(media_url(section)).text
            assert 'id="product-identity"' in text
            assert "正在载入商品名称" in text
            # 层级：商品 key + 状态 / 类型 / 当前 Revision + 结构统计
            assert 'id="product-key"' in text and KEY in text
            assert "当前 Revision" in text
            assert "启用中变体" in text
            for label in ("状态", "类型", "Revision", "款式", "变体", "素材"):
                assert label in text
            # 封面槽为载入骨架，无真实图片 src / 无伪造数值
            assert "识别封面" in text
            assert "正在载入…" in text
            assert "<img" not in text


def test_media_gallery_panel_browse_only() -> None:
    """素材库只浏览：无上传/替换/删除/排序等写控件，只有查看器骨架。"""
    app = build_app()
    with client_for(app, "bob") as client:
        frag = panels_of(client.get(media_url("gallery")).text)["gallery"]
        for ident in ("gallery-summary", "gallery-filters", "gallery-grid"):
            assert f'id="{ident}"' in frag
        for banned in ("<button", "<input", "type=\"file\"", "上传", "替换", "删除", "排序"):
            assert banned not in frag, f"Gallery 不应出现 {banned}"
        assert "大图查看器" in frag
        # 大图查看器只读说明（无写按钮/文件选择）
        assert "只读查看" in frag and "不提供写按钮与文件选择" in frag


def test_media_gallery_uses_shared_preview_layer() -> None:
    """素材库接入共享预览层：页面不内联预览层 DOM（由 media_preview.js 惰性创建），
    只声明共享预览入口文案，并加载共享预览层资源。"""
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(media_url("gallery")).text
        assert "共享预览层" in text
        # 预览层 DOM 不在服务端 HTML 中（由共享模块创建）
        for ident in ("media-preview", "media-preview-dialog", "media-preview-image"):
            assert f'id="{ident}"' not in text
        assert "/static/js/media_preview.js" in text
        assert "/static/css/media_preview.css" in text


def test_media_detail_panel_style_then_variant_workspace_no_arrow_glyphs() -> None:
    """详情图区：先选款式、再选变体，只维护当前选中变体的有序详情图；模板保留款式 /
    变体选择宿主、编辑操作宿主与当前变体工作区宿主，但不再声明“同屏铺开全部变体编辑
    组”；不使用 ▲/▼ 箭头字形按钮（上移 / 下移为文字按钮，由 JS 按权限构建）。"""
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get(media_url("detail"))
        assert page.status_code == 200
        frag = panels_of(page.text)["detail"]
        for ident in ("detail-style-select", "detail-variant-list", "detail-actions",
                      "detail-add-input", "detail-apply-all", "detail-list"):
            assert f'id="{ident}"' in frag
        for text in ("先选择款式", "再选择变体", "当前选中变体", "当前变体详情图",
                     "添加图片", "应用到全部启用中变体"):
            assert text in frag
        # 旧版的“全部启用中变体同屏编辑组”描述不再出现在详情图区
        for dropped in ("启用中变体同屏展示", "启用中变体同屏", "详情图列表"):
            assert dropped not in frag, f"详情图区不应再声明：{dropped}"
        assert "⋮⋮" not in frag  # 拖拽手柄由 JS 渲染；模板只声明容器
        assert "▲" not in page.text and "▼" not in page.text
        assert "<button" not in frag


def test_media_detail_page_keeps_v2_shell_and_other_panels() -> None:
    """详情图交互调整不得改动 V2 页面壳：身份头、侧栏分区导航顺序（主图版本 → 详情图
    → 素材库）、共享预览层引用、其它三个任务区容器与“仅当前分区展开”规则保持不变。"""
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(media_url("detail")).text
        assert 'id="product-identity"' in text
        nav = nav_of(text)
        image_group = nav[nav.index("图片"):]
        positions = [image_group.index(SECTION_TITLE[sec])
                     for sec in ("hero", "detail", "gallery")]
        assert positions == sorted(positions), image_group
        _assert_local_module_path(text, "media_preview.js")
        assert '/static/css/media_preview.css' in text
        for ident in ("panel-hero", "hero-list", "hero-editor",
                      "panel-gallery", "gallery-grid", "panel-diagnostics",
                      "diagnostic-list"):
            assert f'id="{ident}"' in text
        # 只有详情图分区展开，其它分区仍以 hidden 内联存在
        panels = panels_of(text)
        for sec in SECTIONS:
            is_current = sec == "detail"
            assert ("hidden" not in panel_open_tag(panels[sec])) is is_current

def test_media_hero_panel_state_legend() -> None:
    """主图区清楚表达：命名版本覆盖全量启用中变体、草稿/可用/已归档语义；
    READY 只写作“可用”，不出现当前 / 默认主图语义。"""
    app = build_app()
    with client_for(app, "bob") as client:
        frag = panels_of(client.get(media_url("hero")).text)["hero"]
        for ident in ("hero-summary", "hero-create", "hero-list", "hero-editor"):
            assert f'id="{ident}"' in frag
        for text in ("草稿", "可用", "已归档", "不可变", "克隆",
                     "每个版本为商品各变体保存一张主图", "版本列表", "选中版本详情"):
            assert text in frag
        assert "READY" not in frag
        # 可用版本保持不可变，通过编辑草稿修正图片。
        assert "可用版本点击“修改主图”进入可编辑草稿" in frag


def test_media_diagnostics_panel_readonly_no_fix_button() -> None:
    """诊断只展示 问题/影响/建议/检查时间；无修复按钮、无写控件。"""
    app = build_app()
    with client_for(app, "bob") as client:
        frag = panels_of(client.get(media_url("diagnostics")).text)["diagnostics"]
        for ident in ("diagnostic-summary", "diagnostic-list"):
            assert f'id="{ident}"' in frag
        for text in ("问题", "影响", "建议", "检查时间", "只读"):
            assert text in frag
        assert "不提供修复按钮" in frag
        assert "<button" not in frag and "<input" not in frag


# ---------------------------------------------------------------------------
# 页面级只读与安全（无写控件 / Viewer 说明 / 安全门禁 / 本地资源）
# ---------------------------------------------------------------------------


def test_media_page_no_global_write_controls_and_no_old_term() -> None:
    """页面壳整体不提供任何写按钮/文件输入；无内联脚本/样式；无外部资源。"""
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(media_url("gallery")).text
        assert "<button" not in text
        assert "<input" not in text
        assert 'type="file"' not in text
        # 唯一脚本引用是随包本地 ES Module（无内联脚本内容/属性），
        # 且共享预览层先于页面模块加载。
        module_sources = _module_script_sources(text)
        assert len(module_sources) == 2
        _assert_local_module_path(text, "media_preview.js")
        _assert_local_module_path(text, "media.js")
        assert urlsplit(module_sources[0]).path == "/static/js/media_preview.js"
        assert urlsplit(module_sources[1]).path == "/static/js/media.js"
        assert "<script>" not in text  # 不存在无 src 的内联脚本块
        assert "onclick=" not in text
        assert "javascript:" not in text
        assert 'style="' not in text
        _no_external_resources(text)


def test_media_local_es_module_reference_on_every_section() -> None:
    """每个任务区页面都经 base.html scripts block 引用本地共享预览层与 media.js，
    且共享预览层先加载（media.js 只调用 window.CommerceOpsMediaPreview）。无外部 URL。"""
    app = build_app()
    with client_for(app, "bob") as client:
        for section in SECTIONS:
            text = client.get(media_url(section)).text
            # 本地模块各引用恰好一处；无任何外部/协议相对资源
            assert text.count("/static/js/media_preview.js") == 1
            assert text.count("/static/js/media.js") == 1
            module_sources = _module_script_sources(text)
            assert len(module_sources) == 2
            _assert_local_module_path(text, "media_preview.js")
            _assert_local_module_path(text, "media.js")
            assert urlsplit(module_sources[0]).path == "/static/js/media_preview.js"
            assert urlsplit(module_sources[1]).path == "/static/js/media.js"
            _no_external_resources(text)


def test_media_viewer_role_readonly_note_only_for_viewer() -> None:
    """Viewer（查看者）：页面级只读说明；编辑者无该说明；两者均无写控件。"""
    app = build_app()
    with client_for(app, "alice") as client:
        text = client.get(media_url("gallery")).text
        assert "notice notice-readonly" in text
        assert "当前为「查看者」角色" in text
        assert 'name="app-can-write" content=""' in text
    with client_for(app, "bob") as client:
        text = client.get(media_url("gallery")).text
        assert "notice notice-readonly" not in text
        assert "当前为「" not in text
        assert 'name="app-can-write" content="1"' in text


def test_media_role_and_csrf_meta_present() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(media_url("hero")).text
        assert 'name="app-role" content="editor"' in text
        assert text.count('name="csrf-token" content="') == 1


def test_media_pages_under_security_gate_401_without_identity() -> None:
    app = build_app()
    with TestClient(app, headers={}) as client:
        resp = client.get(media_url("gallery"))
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "unauthorized"


def test_media_css_and_assets_served_locally_no_external() -> None:
    """本地 CSS 引用、键盘焦点、非颜色状态与窄屏降级；无外部 URL/CDN。"""
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get(media_url("gallery"))
        # 页面引用随包本地 CSS（app.css 由基础模板提供）+ 共享预览层 CSS
        assert "/static/css/app.css" in page.text
        assert "/static/css/media.css" in page.text
        assert "/static/css/media_preview.css" in page.text
        _no_external_resources(page.text)

        css = client.get("/static/css/media.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        assert ":focus-visible" in css.text
        assert "@media (max-width: 1080px)" in css.text
        # 深墨导航 / 青绿强调 / 橙色风险与 hidden 胜出规则存在
        for needle in ("--ink-nav", "--risk", "aria-current", "[hidden]"):
            assert needle in css.text
        assert "http" not in css.text
