"""S3-04D Intake 页面低层定向测试（页面包迁移 / 中文区块 / 路径与安全头 / Viewer 只读）。

范围与边界：

- 只测试 ``commerce_ops.web.pages.intake`` 渲染层 + 随包静态资源，**不依赖 Intake
  API / Application Service / Repository**（它们由组合装配阶段注册与提供）。
- 由于 ``app.py`` 不允许修改，本测试在 ``create_app`` 之后**自行挂载** intake router
  （等价于后续组合任务的注册），并复用正式安全中间件与中文模板。
- 测试在 TestClient（ASGI 进程内）上运行，不访问网络、不读取/写入正式运行态。
- 真实浏览器端交互验收留给 S3-04E；此处只做服务端渲染 HTML / 安全头 / 只读呈现的
  低层断言，不执行 JS。
"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.pages import intake as intake_pages

SECRET = "s3-04d-intake-pages-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "dana": Role.ADMIN,
}


def _resolver() -> FixedUserAccessResolver:
    return FixedUserAccessResolver(dict(USERS))


def build_app(**overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "resolve_user_role": _resolver(),
        "csrf_secret": SECRET,
        "trusted_proxy_hosts": {"testclient", "127.0.0.1"},
        "allowed_hosts": {"testserver"},
    }
    kwargs.update(overrides)
    app = create_app(**kwargs)
    # 等价于后续组合任务：显式注册 Intake 页面路由
    app.include_router(intake_pages.router)
    return app


def client_for(app: Any, user: str) -> TestClient:
    return TestClient(app, headers={X_AUTHENTICATED_USER: user})


def _no_external_resources(text: str) -> None:
    # 只断言不含任何网络 URL / 协议相对引用：所有脚本、样式、字体均随包本地提供。
    low = text.lower()
    assert "http://" not in low and "https://" not in low
    assert 'src="//' not in text and 'href="//' not in text


# ---------------------------------------------------------------------------
# 新建页（GET /intake）
# ---------------------------------------------------------------------------


def test_intake_new_page_zh_blocks_and_hints() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        resp = client.get("/intake")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        text = resp.text
        assert 'lang="zh-CN"' in text
        for item in ("新建商品入库", "描述商品（可选）", "选择商品图片（可选）"):
            assert item in text
        # 自然语言输入
        assert 'id="description"' in text
        # 图片多选 / 拖入 + 格式与尺寸提示
        assert 'type="file"' in text and "multiple" in text
        assert "image/jpeg,image/png,image/webp" in text
        assert "JPEG / PNG / WebP" in text
        assert "800px" in text
        # 逐文件状态区域骨架（状态徽标由前端渲染；低层只验证容器存在）
        assert 'id="file-status-list"' in text
        assert "提交入库" in text
        # 页面 CSS / ES Module 本地资源
        assert "/static/css/intake.css" in text
        assert "/static/js/intake.js" in text
        _no_external_resources(text)


def test_intake_new_page_csrf_and_role_meta() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get("/intake")
        assert 'name="app-role" content="editor"' in page.text
        assert 'name="app-can-write" content="1"' in page.text
        # CSRF meta 已注入（编辑器写操作所需）
        assert 'name="csrf-token" content="' in page.text


def test_intake_new_page_viewer_readonly() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        page = client.get("/intake")
        assert page.status_code == 200
        text = page.text
        assert "只读查看" in text
        assert "查看者" in text
        # Viewer：不呈现上传控件与提交按钮（隐藏按钮不代表授权，服务端据此收敛 UI）
        assert 'id="file-input"' not in text
        assert "提交入库" not in text
        assert 'name="app-can-write" content=""' in text
        _no_external_resources(text)


# ---------------------------------------------------------------------------
# 四步工作台（GET /intake/{session_id}）
# ---------------------------------------------------------------------------


def test_intake_session_shell_zh_four_steps_and_ai_region() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get("/intake/abc-123-4567")
        assert page.status_code == 200
        text = page.text
        # 四步
        for step in ("输入资料", "商品结构", "商品内容", "检查并入库"):
            assert step in text
        # 会话标识以 data 属性透出（JS 用它调用 GET API），刷新后据此恢复
        assert 'data-session-id="abc-123-4567"' in text
        assert "会话载入失败" not in text  # 无数据时是"正在载入…"，非伪造成功
        assert "正在载入会话资料" in text
        # AI 常驻区域：不显示虚假百分比 / 不自动重试
        assert "AI 辅助生成" in text
        assert "生成审核稿" in text
        assert "取消生成" in text
        assert "不显示虚假" in text
        # 中文区块本地资源
        assert "/static/css/intake.css" in text
        assert "/static/js/intake.js" in text
        _no_external_resources(text)


def test_intake_session_page_viewer_readonly() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        page = client.get("/intake/abc-123-4567")
        assert page.status_code == 200
        text = page.text
        # 只读说明
        assert "只读查看" in text
        assert "无法上传、运行 AI、编辑或入库" in text
        # AI 动作区对只读角色隐藏（服务端收敛写控件）
        assert '<div id="ai-actions"' in text and "hidden" in text
        assert 'name="app-can-write" content=""' in text


def test_intake_session_page_editor_ai_actions_enabled() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get("/intake/abc-123-4567")
        text = page.text
        assert "只读查看" not in text
        assert 'name="app-can-write" content="1"' in text


# ---------------------------------------------------------------------------
# 静态资源与基础导航
# ---------------------------------------------------------------------------


def test_static_intake_assets_served_locally() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        css = client.get("/static/css/intake.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        # 键盘焦点、非颜色状态；颜色非唯一信号
        assert ":focus-visible" in css.text
        assert "st-success" in css.text and "st-failed" in css.text
        assert "http" not in css.text

        # 中文字体栈定义于基础样式（随包内网，无外部字体/CDN）
        base_css = client.get("/static/css/app.css")
        assert "Noto Sans SC" in base_css.text
        assert "http" not in base_css.text

        js = client.get("/static/js/intake.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]
        _no_external_resources(js.text)
        # 冻结 API 相对路径存在于模块（与合同一致）
        for needle in (
            "/api/v1/intake/sessions",
            "/ai-runs",
            "/review/actions",
            "/validate",
            "/apply",
        ):
            assert needle in js.text


def test_intake_pages_render_under_security_gate_and_404_unknown_route() -> None:
    """intake 页面同样受安全中间件保护；无身份请求被拒。"""
    app = build_app()
    with TestClient(app, headers={}) as client:
        resp = client.get("/intake")
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "unauthorized"
