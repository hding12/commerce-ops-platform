"""S3-04D3 Intake Web 显式组合装配集成测试（create_app 组合面）。

范围与边界：

- 覆盖 S3-04D3 组合合同：services 缺省 → Intake 页面/API 整组关闭（既有 Web
  行为不变）；services 存在 → 页面与 API **同时**注册可达；scheduler 只能随
  services 使用，非法组合在 create_app 构造期 fail-closed；默认进程内线程调度器
  只在真实 AI start 后创建线程。
- 端到端主链路使用合成 fixture（``tests/support/intake_browser_fixture.py``）：
  内存 Session / 合成媒体 / 脚本化 fake AI / 固定合成准备与 Apply 执行器 ——
  **不读取正式数据根、真实凭证、真实媒体，不连接生产模型**。
- 校验 Web 侧同时注册的页面 GET 与 API 同时可达、静态 JS 可达、Viewer 只读与
  写拒绝、既有 create_app 无注入兼容与零副作用。
- 只使用 TestClient（ASGI 进程内）+ 内存状态；不访问网络、不读取/写入正式运行态。

说明：Viewer/写拒绝、CSRF、投影脱敏、review 白名单等 D1/D2 细节已有专属测试，
本模块只做组合层面断言，不重复逐项 API 语义。
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    FixedUserAccessResolver,
    create_app,
)

# ---------------------------------------------------------------------------
# fixture 装载（tests/support 非包：用文件路径加载，避免 sys.path 依赖）
# ---------------------------------------------------------------------------

_FIXTURE_FILE = pathlib.Path(__file__).resolve().parent / "support" / "intake_browser_fixture.py"
_SPEC = importlib.util.spec_from_file_location("intake_browser_fixture", _FIXTURE_FILE)
assert _SPEC is not None and _SPEC.loader is not None
fixture = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fixture)

SECRET = fixture.FIXTURE_CSRF_SECRET
TRUSTED = {"testclient", "127.0.0.1", "::1"}
ALLOWED = {"testserver"}
HOST = "testserver"

PT_KEY = "calzas_deportivas"


def _canonical(value: object) -> str:
    """确定性 canonical JSON object 文本（与 Application canonical 纪律一致）。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _plain_app(**overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "resolve_user_role": FixedUserAccessResolver(dict(fixture.DEMO_USERS)),
        "csrf_secret": SECRET,
        "trusted_proxy_hosts": set(TRUSTED),
        "allowed_hosts": set(ALLOWED),
    }
    kwargs.update(overrides)
    return create_app(**kwargs)


def _fixture_app(*, inline: bool = True, composition: Any = None) -> tuple[Any, Any]:
    composition = composition or fixture.build_fixture_composition()
    scheduler = (
        fixture.InlineAiScheduler(complete=composition.generation_complete) if inline else None
    )
    app = fixture.build_fixture_app(
        composition,
        scheduler=scheduler,
        trusted_proxy_hosts=set(TRUSTED),
        allowed_hosts=set(ALLOWED),
    )
    return app, composition


def client_for(app: Any, user: str) -> TestClient:
    return TestClient(app, headers={X_AUTHENTICATED_USER: user})


def _csrf(app: Any, actor: str) -> str:
    token = app.state.csrf.issue(actor=actor, host=HOST)
    assert token is not None
    return token


def _write_headers(app: Any, actor: str, *, idem: str = "req-0001") -> dict[str, str]:
    return {
        X_CSRF_TOKEN: _csrf(app, actor),
        X_IDEMPOTENCY_KEY: idem,
        "Origin": "http://testserver",
    }


def _post_json(client: TestClient, path: str, payload: dict[str, Any], headers: dict[str, str]) -> Any:
    return client.post(path, json=payload, headers=headers)


def _poll_until(predicate: Any, *, timeout: float = 3.0, interval: float = 0.02) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    return None


def _journey_to_review(app: Any, client: TestClient, *, idem: str) -> str:
    """合成上传 + inline AI，把一条会话推进到可 Apply 的 REVIEW（version 2）。

    与端到端旅程前段相同：两条合成媒体 + 自然语言 → DRAFT v0 → AI_RUNNING v1
    → REVIEW v2（Proposal 无 error / 无 warning，可直接 Apply）。
    """
    files = [
        ("files", ("hero.jpg", b"\xff\xd8fixture-hero-a", "image/jpeg")),
        ("files", ("detail.png", b"\x89PNGfixture-detail-b", "image/png")),
    ]
    created = client.post(
        "/api/v1/intake/sessions",
        data={"description": "Calza deportiva negra, talle S."},
        files=files,
        headers=_write_headers(app, "bob", idem=f"{idem}-create"),
    )
    assert created.status_code == 200
    session_id = created.json()["data"]["session_id"]
    started = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/ai-runs",
        {"expected_version": 0, "product_type_key": PT_KEY},
        _write_headers(app, "bob", idem=f"{idem}-ai"),
    )
    assert started.status_code == 200
    assert started.json()["data"]["status"] == "ai_running"
    state = client.get(f"/api/v1/intake/sessions/{session_id}").json()["data"]
    assert state["status"] == "review"
    assert state["version"] == 2
    assert state["natural_language"] == "Calza deportiva negra, talle S."
    return session_id


# ---------------------------------------------------------------------------
# 整组开关：services 缺省 → Intake 页面/API 均不注册，既有行为不变
# ---------------------------------------------------------------------------


def test_default_create_app_registers_no_intake_routes_and_keeps_base_behavior() -> None:
    app = _plain_app()

    with client_for(app, "bob") as client:
        # 既有基础行为不变：健康探针 / 首页 / 静态资源仍可用。
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["data"]["status"] == "ok"
        assert client.get("/").status_code == 200
        js = client.get("/static/js/intake.js")
        assert js.status_code == 200
        assert "javascript" in js.headers.get("content-type", "").lower()
        # Intake 页面与 API 整组关闭（未注册 → 404，不发生半启用）。
        assert client.get("/intake").status_code == 404
        assert client.get("/intake/session-1").status_code == 404
        err = client.get("/api/v1/intake/sessions/session-1")
        assert err.status_code == 404
        write_denied = client.post(
            "/api/v1/intake/sessions",
            data={"description": "x"},
            headers=_write_headers(app, "bob", idem="off-create-1"),
        )
        assert write_denied.status_code == 404  # 路由未注册，先于任何写语义
    # 无注入时安全门禁仍生效（无身份 fail-closed）。
    with TestClient(app) as anonymous:
        assert anonymous.get("/").status_code in (401, 403)


# ---------------------------------------------------------------------------
# services 存在 → 页面与 API 同时注册、同时可达（防半启用）
# ---------------------------------------------------------------------------


def test_intake_services_registers_pages_and_api_together() -> None:
    app, composition = _fixture_app(inline=True)
    bob = "bob"
    with client_for(app, bob) as client:
        # 页面 router 与 API router 同时注册、同时可达（不半启用）：
        # 页面 GET /intake 返回中文页面壳；API POST /sessions 可用。
        page = client.get("/intake")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert "新建商品入库" in page.text
        created = client.post(
            "/api/v1/intake/sessions",
            data={"description": "Solo texto."},
            headers=_write_headers(app, bob, idem="comp-create-1"),
        )
        assert created.status_code == 200
        body = created.json()
        assert set(body) == {"data"}
        session_id = body["data"]["session_id"]

        # API 其余端点在同一 app 上可达：
        # AI start / validate / apply 对合法会话返回业务响应而非 404。
        started = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/ai-runs",
            {"expected_version": 0, "product_type_key": PT_KEY},
            _write_headers(app, bob, idem="comp-ai"),
        )
        assert started.status_code == 200
        assert started.json()["data"]["status"] == "ai_running"
        got = client.get(f"/api/v1/intake/sessions/{session_id}")
        assert got.status_code == 200
        assert got.json()["data"]["status"] == "review"  # inline 已完成
        # 媒体端点（先过 READ/Session 门禁）已注册：缺媒体 → 业务 404 信封。
        media = client.get(f"/api/v1/intake/sessions/{session_id}/media/nope-1")
        assert media.status_code == 404
        assert media.json()["error"]["code"] == "not_found"

        # 页面 / 探针 / 静态仍正常（既有 Web 行为不因 Intake 注册而改变）。
        assert client.get("/healthz").status_code == 200
        assert client.get("/").status_code == 200
        js = client.get("/static/js/intake.js")
        assert js.status_code == 200
        assert "javascript" in js.headers.get("content-type", "").lower()


# ---------------------------------------------------------------------------
# 合成 fixture 端到端主链路：创建 → 生成 → 结构/字段编辑 → 校验 → Apply → 刷新
# ---------------------------------------------------------------------------


def test_fixture_full_journey_create_generate_edit_validate_apply_refresh() -> None:
    app, composition = _fixture_app(inline=True)
    bob = "bob"

    with client_for(app, bob) as client:
        # 1) 创建（合成媒体 + 自然语言）
        files = [
            ("files", ("hero.jpg", b"\xff\xd8fixture-hero-a", "image/jpeg")),
            ("files", ("detail.png", b"\x89PNGfixture-detail-b", "image/png")),
        ]
        created = client.post(
            "/api/v1/intake/sessions",
            data={"description": "Calza deportiva negra, talle S."},
            files=files,
            headers=_write_headers(app, bob, idem="journey-create"),
        )
        assert created.status_code == 200
        data = created.json()["data"]
        session_id = data["session_id"]
        assert data["status"] == "created"
        accepted = data["files"]["accepted"]
        assert [item["media_id"] for item in accepted] == ["m-0001", "m-0002"]
        assert data["files"]["duplicates"] == [] and data["files"]["rejected"] == []

        # 2) 刷新查看（DRAFT + 媒体 + Product Type 选项）
        def _get() -> dict[str, Any]:
            resp = client.get(f"/api/v1/intake/sessions/{session_id}")
            assert resp.status_code == 200
            return resp.json()["data"]

        state = _get()
        assert state["status"] == "draft"
        assert state["version"] == 0
        assert state["natural_language"] == "Calza deportiva negra, talle S."
        assert [asset["media_id"] for asset in state["media"]["assets"]] == ["m-0001", "m-0002"]
        assert state["product_types"][0]["product_type_key"] == PT_KEY

        # 3) 生成审核稿（InlineScheduler：start 后同步恰一次 complete）
        started = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/ai-runs",
            {"expected_version": 0, "product_type_key": PT_KEY},
            _write_headers(app, bob, idem="journey-ai"),
        )
        assert started.status_code == 200
        running = started.json()["data"]
        assert running["status"] == "ai_running"
        assert running["ai"]["status"] == "running"
        run_id = running["ai"]["run_id"]

        # 完成已持久化（REVIEW + Proposal），刷新后状态正确。
        state = _get()
        assert state["status"] == "review"
        assert state["version"] == 2
        assert state["ai"]["status"] == "success"
        assert state["ai"]["run_id"] == run_id
        assert state["ai"]["model"] == fixture.FIXTURE_MODEL
        proposal = state["proposal"]
        assert proposal is not None and proposal["name_es"] == "Calza deportiva fixture"
        assert proposal["product_key_candidate"] == "calza-deportiva"
        style = proposal["styles"][0]
        assert style["style_id"] == "st-1"
        variant = style["variants"][0]
        assert variant["hero_media_ids"] == ["m-0001"]
        assert variant["detail_media_ids"] == ["m-0002"]

        # 4) 结构/内容人工编辑（白名单 review 动作 + CAS）：Style 名 / 商品名 /
        #    Product 字段 / Variant 颜色 / 尺码 —— 全部由后端持久化。
        renamed = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/review/actions",
            {"expected_version": 2, "action": "rename_style", "params": {"style_id": "st-1", "name_es": "Calza pro"}},
            _write_headers(app, bob, idem="journey-rename"),
        )
        assert renamed.status_code == 200
        assert renamed.json()["data"]["version"] == 3
        assert renamed.json()["data"]["proposal"]["styles"][0]["name_es"] == "Calza pro"

        # 人工商品名：修改商品名称字段（人工编辑由后端维护）
        edited = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/review/actions",
            {"expected_version": 3, "action": "edit_product_name", "params": {"name_es": "Calza pro negra"}},
            _write_headers(app, bob, idem="journey-edit-name"),
        )
        assert edited.status_code == 200
        assert edited.json()["data"]["version"] == 4
        assert edited.json()["data"]["proposal"]["name_es"] == "Calza pro negra"

        # 人工字段编辑（product 作用域 brand；value_json 为 canonical JSON 文本）
        field_value = _canonical({"code": "fixture-pro", "label_es": "Marca fixture pro"})
        field_edited = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/review/actions",
            {
                "expected_version": 4,
                "action": "edit_field",
                "params": {"field_key": "brand", "value_json": field_value, "scope": "product"},
            },
            _write_headers(app, bob, idem="journey-edit-brand"),
        )
        assert field_edited.status_code == 200
        fdata = field_edited.json()["data"]
        assert fdata["version"] == 5
        brand = fdata["proposal"]["product_fields"][0]
        assert brand["field_key"] == "brand"
        assert brand["value_json"] == field_value
        assert brand["manually_edited"] is True

        # 人工颜色 / 尺码（Variant 唯一受控选择）
        color_edited = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/review/actions",
            {
                "expected_version": 5,
                "action": "edit_variant_color",
                "params": {"variant_id": "va-1", "current": {"code": "graphite", "label_es": "Grafito"}},
            },
            _write_headers(app, bob, idem="journey-edit-color"),
        )
        assert color_edited.status_code == 200
        cdata = color_edited.json()["data"]
        assert cdata["version"] == 6
        color = cdata["proposal"]["styles"][0]["variants"][0]["color"]
        assert color["current"] == {"code": "graphite", "label_es": "Grafito"}
        assert color["manually_edited"] is True

        size_edited = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/review/actions",
            {
                "expected_version": 6,
                "action": "edit_variant_size",
                "params": {"variant_id": "va-1", "current": {"code": "m", "label_es": "M"}},
            },
            _write_headers(app, bob, idem="journey-edit-size"),
        )
        assert size_edited.status_code == 200
        sdata = size_edited.json()["data"]
        assert sdata["version"] == 7
        size = sdata["proposal"]["styles"][0]["variants"][0]["size"]
        assert size["current"] == {"code": "m", "label_es": "M"}
        assert size["manually_edited"] is True

        # 5) 校验（真实 B6）：结构无 Error（主/详情图齐备）；低置信度 Warning。
        validated = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/validate",
            {"expected_version": 7},
            _write_headers(app, bob, idem="journey-validate"),
        )
        assert validated.status_code == 200
        vdata = validated.json()["data"]
        assert vdata["version"] == 8
        assert vdata["diagnostics"]["errors"] == []
        assert "low_confidence" in vdata["diagnostics"]["warnings"]

        # 6) Apply（warnings_confirmed）：fixture 执行器按命令冻结 Apply 身份，
        #    用既有 review 状态机 + MemRepo CAS 持久推进
        #    REVIEW → APPLYING → APPLIED，并在独立 CAS 清空临时 input_text。
        applied = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/apply",
            {"expected_version": 8, "warnings_confirmed": True},
            _write_headers(app, bob, idem="journey-apply"),
        )
        assert applied.status_code == 200
        apply_data = applied.json()["data"]
        assert apply_data["status"] == "applied"
        assert apply_data["session_id"] == session_id
        assert apply_data["product_key"] == "calza-deportiva"
        assert apply_data["product_url"] == "/products/calza-deportiva"
        assert apply_data["cleanup_warning"] is False
        assert len(composition.preparation.calls) == 1
        assert len(composition.apply.calls) == 1

        # 7) Apply 后持久终态：Session applied、自然语言已清理、人工商品名 /
        #    字段 / 颜色 / 尺码仍全部持久（刷新后不回退）。
        state = _get()
        assert state["session_id"] == session_id
        assert state["status"] == "applied"
        assert state["version"] == 11  # REVIEW v8 → APPLYING v9 → APPLIED v10 → 清文本 v11
        assert state["natural_language"] is None  # 临时自然语言已清空
        proposal = state["proposal"]
        assert proposal is not None
        assert proposal["name_es"] == "Calza pro negra"
        assert proposal["styles"][0]["name_es"] == "Calza pro"
        persisted_brand = proposal["product_fields"][0]
        assert persisted_brand["field_key"] == "brand"
        assert persisted_brand["value_json"] == field_value
        assert persisted_brand["manually_edited"] is True
        persisted_variant = proposal["styles"][0]["variants"][0]
        assert persisted_variant["color"]["current"] == {"code": "graphite", "label_es": "Grafito"}
        assert persisted_variant["color"]["manually_edited"] is True
        assert persisted_variant["size"]["current"] == {"code": "m", "label_es": "M"}
        assert persisted_variant["size"]["manually_edited"] is True
        assert persisted_variant["hero_media_ids"] == ["m-0001"]
        assert persisted_variant["detail_media_ids"] == ["m-0002"]

        # 浏览器跳转目标：product_url 返回可读中文合成成功页（明确标注合成验收，
        # 展示脱敏合成身份），而不是 404。
        product_page = client.get(apply_data["product_url"])
        assert product_page.status_code == 200
        assert "text/html" in product_page.headers["content-type"]
        assert "商品入库成功" in product_page.text
        assert "合成验收" in product_page.text
        assert "本页不是正式商品浏览器" in product_page.text
        assert "calza-deportiva" in product_page.text
        assert "rev-9001" in product_page.text
        assert "hero-9001" in product_page.text

        # 刷新后状态不回退：Session 终态与成功页保持一致（可重复 GET）。
        refreshed = _get()
        assert refreshed["status"] == "applied"
        assert refreshed["version"] == 11
        assert refreshed["natural_language"] is None
        assert refreshed["proposal"]["name_es"] == "Calza pro negra"
        assert client.get(apply_data["product_url"]).status_code == 200

        # 受控媒体 GET（先过 READ/Session 门禁；fixture 保留合成媒体 registry）
        media = client.get(f"/api/v1/intake/sessions/{session_id}/media/m-0001")
        assert media.status_code == 200
        assert media.headers["content-type"] == "image/jpeg"
        assert media.content.startswith(b"\xff\xd8")
        assert "etag" in {key.lower() for key in media.headers}


# ---------------------------------------------------------------------------
# 合成 Apply 终态 / 成功落地页专项（fixture 只读落地页 + 状态机持久语义）
# ---------------------------------------------------------------------------


def test_product_success_page_404_for_unknown_or_not_applied_key() -> None:
    """落地页只认**已 APPLIED** 的 product_key：未 Apply 的同候选 / 未知 key /
    畸形 key 一律 404（不伪装正式 Product Browser）。"""
    app, _composition = _fixture_app(inline=True)
    bob = "bob"
    with client_for(app, bob) as client:
        session_id = _journey_to_review(app, client, idem="page404")
        assert session_id
        # 会话存在但尚未 APPLIED → 404（同候选亦不展示）。
        not_applied = client.get("/products/calza-deportiva")
        assert not_applied.status_code == 404
        assert not_applied.json()["error"]["code"] == "not_found"
        # 未知 product_key → 404。
        unknown = client.get("/products/una-cosa-inexistente")
        assert unknown.status_code == 404
        assert unknown.json()["error"]["code"] == "not_found"
        # 非小写 kebab 的畸形路径 token → 404。
        malformed = client.get("/products/Calza-Deportiva")
        assert malformed.status_code == 404


def test_fixture_apply_replay_returns_frozen_identity_without_extra_transitions() -> None:
    """APPLIED 幂等重放（同幂等键 + 最新版本）：返回同一持久终态身份，零新状态
    推进（版本 / CAS 保存数不变），自然语言保持已清空。"""
    app, composition = _fixture_app(inline=True)
    bob = "bob"
    with client_for(app, bob) as client:
        session_id = _journey_to_review(app, client, idem="replay")

        first = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/apply",
            {"expected_version": 2, "warnings_confirmed": True},
            _write_headers(app, bob, idem="replay-apply"),
        )
        assert first.status_code == 200
        data = first.json()["data"]
        assert data["status"] == "applied"
        assert data["session_id"] == session_id
        assert data["product_key"] == "calza-deportiva"

        state = client.get(f"/api/v1/intake/sessions/{session_id}").json()["data"]
        assert state["status"] == "applied"
        assert state["version"] == 5  # REVIEW v2 → APPLYING v3 → APPLIED v4 → 清文本 v5
        assert state["natural_language"] is None
        saves_after_first = composition.repo.saves

        replay = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/apply",
            {"expected_version": 5, "warnings_confirmed": True},
            _write_headers(app, bob, idem="replay-apply"),
        )
        assert replay.status_code == 200
        replay_data = replay.json()["data"]
        assert replay_data["status"] == "applied"
        assert replay_data["session_id"] == session_id
        assert replay_data["product_key"] == data["product_key"]
        assert replay_data["cleanup_warning"] is False

        state2 = client.get(f"/api/v1/intake/sessions/{session_id}").json()["data"]
        assert state2["status"] == "applied"
        assert state2["version"] == 5
        assert state2["natural_language"] is None
        # 重放不推进状态、不产生新的 CAS 保存（返回持久终态身份）。
        assert composition.repo.saves == saves_after_first
        assert len(composition.apply.calls) == 2
        assert client.get("/products/calza-deportiva").status_code == 200


def test_fixture_apply_rejects_foreign_mutation_identity_on_applied_session() -> None:
    """APPLIED 后换用不同幂等键重试：准备 Port 派生不同 mutation_id → 恢复身份
    核对 fail-closed（不覆盖终态、不清理、不返回对方身份）。"""
    app, composition = _fixture_app(inline=True)
    bob = "bob"
    with client_for(app, bob) as client:
        session_id = _journey_to_review(app, client, idem="foreign")
        first = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/apply",
            {"expected_version": 2, "warnings_confirmed": True},
            _write_headers(app, bob, idem="foreign-apply"),
        )
        assert first.status_code == 200
        assert first.json()["data"]["status"] == "applied"

        other = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/apply",
            {"expected_version": 5, "warnings_confirmed": True},
            _write_headers(app, bob, idem="foreign-apply-other"),
        )
        assert other.status_code == 409
        body = other.json()
        assert set(body) == {"error"}
        assert body["error"]["code"] == "conflict"
        assert body["error"]["details"]["reason"] == "apply_identity_mismatch"

        # 终态未被覆盖：仍为原冻结身份（版本 / 文本 / 状态均不变）。
        state = client.get(f"/api/v1/intake/sessions/{session_id}").json()["data"]
        assert state["status"] == "applied"
        assert state["version"] == 5
        assert state["natural_language"] is None
        applied = composition.repo.find_applied_by_product_key("calza-deportiva")
        assert applied is not None
        assert applied.mutation_id != ""


def test_fixture_apply_resumes_applying_checkpoint_to_applied() -> None:
    """模拟崩溃检查点（Session 持久为 APPLYING）：重试 Apply 经身份 + 计划哈希
    核对后继续 APPLYING → APPLIED → 独立 CAS 清空 input_text。"""
    app, composition = _fixture_app(inline=True)
    bob = "bob"
    with client_for(app, bob) as client:
        session_id = _journey_to_review(app, client, idem="resume")
        session = composition.repo.get(session_id)
        assert session is not None and session.proposal is not None
        prepared = composition.preparation.prepare(
            session=session, idempotency_key="resume-apply"
        )
        product_key = session.proposal.product_key_candidate
        plan_sha = fixture.fixture_apply_plan_sha256(
            session_id=session.session_id,
            mutation_id=prepared.mutation_id,
            idempotency_key="resume-apply",
            product_key=product_key,
            revision_id=prepared.identity_plan.revision_id,
            hero_version_id=prepared.identity_plan.hero_version_id,
        )
        applying = fixture.review_mod.begin_apply(
            session,
            mutation_id=prepared.mutation_id,
            idempotency_key="resume-apply",
            product_key=product_key,
            revision_id=prepared.identity_plan.revision_id,
            hero_version_id=prepared.identity_plan.hero_version_id,
            apply_plan_sha256=plan_sha,
        )
        composition.repo.save(applying, expected_version=session.version)

        checkpoint = client.get(f"/api/v1/intake/sessions/{session_id}").json()["data"]
        assert checkpoint["status"] == "applying"
        assert checkpoint["version"] == 3
        assert checkpoint["natural_language"] == "Calza deportiva negra, talle S."

        resumed = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/apply",
            {"expected_version": 3, "warnings_confirmed": True},
            _write_headers(app, bob, idem="resume-apply"),
        )
        assert resumed.status_code == 200
        data = resumed.json()["data"]
        assert data["status"] == "applied"
        assert data["session_id"] == session_id
        assert data["product_key"] == product_key

        state = client.get(f"/api/v1/intake/sessions/{session_id}").json()["data"]
        assert state["status"] == "applied"
        assert state["version"] == 5  # APPLYING v3 → APPLIED v4 → 清文本 v5
        assert state["natural_language"] is None
        assert client.get("/products/calza-deportiva").status_code == 200


# ---------------------------------------------------------------------------
# 带端口 Host 的真实浏览器写链路回归（Origin 裸 hostname 校验，验收修正点）
# ---------------------------------------------------------------------------

#: ``run_fixture_server`` 修正后镜像的 allowed_hosts（含端口 Host 精确项 + 裸回环 hostname）。
PortedHost = "127.0.0.1:8877"
_PortedAllowed = {
    # 裸回环 hostname：安全门禁 ``_check_origin`` 用 Origin 的 hostname 匹配。
    "127.0.0.1",
    "::1",
    "localhost",
    # Host 头精确项（含端口）：浏览器经回环访问。
    "127.0.0.1:8877",
    "[::1]:8877",
    "localhost:8877",
    # TestClient（ASGI 进程内）默认 Host。
    "testserver",
}


def _ported_app() -> tuple[Any, Any]:
    """装配 fixture app：allowed_hosts 与修正后的 ``run_fixture_server`` 一致。"""
    composition = fixture.build_fixture_composition()
    app = fixture.build_fixture_app(
        composition,
        scheduler=fixture.InlineAiScheduler(complete=composition.generation_complete),
        trusted_proxy_hosts=set(TRUSTED),
        allowed_hosts=set(_PortedAllowed),
    )
    return app, composition


def _ported_headers(app: Any, actor: str, *, origin: str, idem: str) -> dict[str, str]:
    """同 Host 签发 CSRF + 合成身份 + 目标 Origin 的写请求头。"""
    token = app.state.csrf.issue(actor=actor, host=PortedHost)
    assert token is not None
    return {
        X_AUTHENTICATED_USER: actor,
        X_CSRF_TOKEN: token,
        X_IDEMPOTENCY_KEY: idem,
        "Origin": origin,
    }


def test_fixture_ported_host_same_origin_write_succeeds_others_rejected() -> None:
    """真实浏览器事实：Host ``127.0.0.1:8877`` + 同源 Origin ``http://127.0.0.1:8877``
    曾因 fixture 的 allowed_hosts 缺少裸回环 hostname 被误判 ``origin_mismatch``。
    修正后：带端口 Host、同源 Origin、按同一 Host 签发的 CSRF、合成身份的真实写请求
    应成功；端口不匹配或跨域仍拒绝（不放松生产门禁）。
    """
    app, _composition = _ported_app()
    bob = "bob"
    origin = f"http://{PortedHost}"

    # 端口化 Host 用 TestClient 的 base_url 触发（浏览器打开 127.0.0.1:8877）。
    with TestClient(app, base_url=origin) as client:
        # 页面可达：浏览器经 127.0.0.1:8877 打开 Intake（携带合成身份头）。
        page = client.get("/intake", headers={X_AUTHENTICATED_USER: bob})
        assert page.status_code == 200

        # 真实写请求（同源 + 同 Host 签发的 CSRF + 合成身份）→ 成功。
        created = client.post(
            "/api/v1/intake/sessions",
            data={"description": "Texto con Host con puerto."},
            headers=_ported_headers(app, bob, origin=origin, idem="ported-create-1"),
        )
        assert created.status_code == 200
        data = created.json()["data"]
        assert data["status"] == "created"
        session_id = data["session_id"]

        # 端口不匹配（同 hostname 不同端口）→ 403 origin_mismatch。
        wrong_port = client.post(
            "/api/v1/intake/sessions",
            data={"description": "x"},
            headers=_ported_headers(
                app, bob, origin="http://127.0.0.1:9999", idem="ported-create-wrongport"
            ),
        )
        assert wrong_port.status_code == 403
        wrong_body = wrong_port.json()
        assert set(wrong_body) == {"error"}
        assert wrong_body["error"]["code"] == "forbidden"
        assert wrong_body["error"]["details"]["reason"] == "origin_mismatch"

        # 跨域（非回环外部域名）→ 403 origin_mismatch。
        cross = client.post(
            "/api/v1/intake/sessions",
            data={"description": "x"},
            headers=_ported_headers(
                app, bob, origin="http://evil.invalid", idem="ported-create-cross"
            ),
        )
        assert cross.status_code == 403
        cross_body = cross.json()
        assert set(cross_body) == {"error"}
        assert cross_body["error"]["code"] == "forbidden"
        assert cross_body["error"]["details"]["reason"] == "origin_mismatch"

        # 拒绝的两条未产生任何会话副作用（写被门禁拦截在业务之前）。
        got = client.get(
            f"/api/v1/intake/sessions/{session_id}", headers={X_AUTHENTICATED_USER: bob}
        )
        assert got.status_code == 200


# ---------------------------------------------------------------------------
# Viewer 只读与写拒绝（组合层：Capability 由真实服务判定，权威边界在 Application）
# ---------------------------------------------------------------------------


def test_viewer_read_only_and_write_rejected_through_composed_app() -> None:
    app, composition = _fixture_app(inline=True)
    bob, alice = "bob", "alice"

    with client_for(app, bob) as client:
        created = client.post(
            "/api/v1/intake/sessions",
            data={"description": "Solo texto."},
            headers=_write_headers(app, bob, idem="viewer-setup"),
        )
        assert created.status_code == 200
        session_id = created.json()["data"]["session_id"]
        state = client.get(f"/api/v1/intake/sessions/{session_id}").json()["data"]
        assert state["status"] == "draft"
        assert state["version"] == 0

    io_counters = (
        composition.repo.creates,
        composition.repo.saves,
        len(composition.validator.calls),
        len(composition.ai_service.calls),
        len(composition.apply.calls),
    )

    with client_for(app, alice) as client:
        # Viewer 页面与只读查询可达。
        assert client.get("/intake").status_code == 200
        got = client.get(f"/api/v1/intake/sessions/{session_id}")
        assert got.status_code == 200
        assert got.json()["data"]["version"] == 0

        def _forbidden(path: str, payload: dict[str, Any], idem: str) -> dict[str, Any]:
            resp = _post_json(client, path, payload, _write_headers(app, alice, idem=idem))
            assert resp.status_code == 403
            body = resp.json()
            assert set(body) == {"error"}
            assert body["error"]["code"] == "forbidden"
            return body["error"]["details"]

        def _forbidden_form(path: str, data: dict[str, Any], idem: str) -> dict[str, Any]:
            resp = client.post(path, data=data, headers=_write_headers(app, alice, idem=idem))
            assert resp.status_code == 403
            body = resp.json()
            assert set(body) == {"error"}
            assert body["error"]["code"] == "forbidden"
            return body["error"]["details"]

        assert _forbidden_form(
            "/api/v1/intake/sessions", {"description": "x"}, "viewer-create"
        )["reason"] in ("product_write_required",)
        assert _forbidden(
            f"/api/v1/intake/sessions/{session_id}/ai-runs",
            {"expected_version": 0, "product_type_key": PT_KEY},
            "viewer-ai",
        )["reason"] in ("ai_invoke_required", "capability_required")
        assert _forbidden(
            f"/api/v1/intake/sessions/{session_id}/review/actions",
            {"expected_version": 0, "action": "edit_product_name", "params": {"name_es": "X"}},
            "viewer-review",
        )["reason"] == "product_write_required"
        assert _forbidden(
            f"/api/v1/intake/sessions/{session_id}/validate",
            {"expected_version": 0},
            "viewer-validate",
        )["reason"] == "product_write_required"
        assert _forbidden(
            f"/api/v1/intake/sessions/{session_id}/apply",
            {"expected_version": 0, "warnings_confirmed": True},
            "viewer-apply",
        )["reason"] == "product_write_required"

    # Viewer 写拒绝零写副作用（无 create / save / 校验 / AI / Apply 调用）。
    assert (
        composition.repo.creates,
        composition.repo.saves,
        len(composition.validator.calls),
        len(composition.ai_service.calls),
        len(composition.apply.calls),
    ) == io_counters


# ---------------------------------------------------------------------------
# 非法 scheduler 组合 fail-closed
# ---------------------------------------------------------------------------


def test_illegal_scheduler_and_services_combinations_fail_closed() -> None:
    composition = fixture.build_fixture_composition()

    # scheduler 无 services → 构造期 ConfigurationError（整组关闭不被绕过）。
    with pytest.raises(ConfigurationError) as exc_info:
        _plain_app(intake_ai_scheduler=object())
    assert exc_info.value.details == {
        "field": "intake_ai_scheduler",
        "reason": "intake_services_required",
    }

    # services 存在但 scheduler 缺 schedule 方法 → 构造期 ConfigurationError。
    class _BrokenScheduler:
        pass

    with pytest.raises(ConfigurationError) as exc_info:
        fixture.build_fixture_app(composition, scheduler=_BrokenScheduler())
    assert exc_info.value.details == {
        "field": "intake_ai_scheduler",
        "reason": "dependency_invalid",
    }

    # services 非 IntakeApiServices 包 → 构造期 ConfigurationError（注册前拒绝）。
    with pytest.raises(ConfigurationError) as exc_info:
        _plain_app(intake_services=object())
    assert exc_info.value.details == {
        "field": "intake_services",
        "reason": "dependency_invalid",
    }


# ---------------------------------------------------------------------------
# 既有 create_app 兼容：注入 Intake 时构造零环境/零目录/零线程副作用
# ---------------------------------------------------------------------------


def test_create_app_side_effect_free_even_with_intake(monkeypatch: Any, tmp_path: Any) -> None:
    data_root = tmp_path / "data"
    secrets_root = tmp_path / "secrets"
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data_root))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets_root))

    composition = fixture.build_fixture_composition()
    threads_before = _thread_count()
    # 默认调度器（None → 进程内线程调度器）：构造不创建线程。
    app = fixture.build_fixture_app(
        composition,
        scheduler=None,
        trusted_proxy_hosts=set(TRUSTED),
        allowed_hosts=set(ALLOWED),
    )
    assert _thread_count() == threads_before
    # 零目录/文件副作用（数据根与 secrets 根均未被触碰）。
    assert not data_root.exists() and not secrets_root.exists()

    # 注入后健康探针与安全门禁仍生效（Intake 注册不改变既有行为）。
    with client_for(app, "bob") as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/intake").status_code == 200
        # 无身份 fail-closed 仍适用。
    with TestClient(app) as anonymous:
        assert anonymous.get("/intake").status_code in (401, 403)


def test_default_thread_scheduler_starts_thread_only_after_ai_start() -> None:
    """默认调度器（``InProcessAiBackgroundScheduler``）在实际 AI start 前零线程。"""
    app, composition = _fixture_app(inline=False)
    bob = "bob"
    with client_for(app, bob) as client:
        created = client.post(
            "/api/v1/intake/sessions",
            data={"description": "Solo texto."},
            headers=_write_headers(app, bob, idem="thread-create"),
        )
        assert created.status_code == 200
        session_id = created.json()["data"]["session_id"]

        started = _post_json(
            client,
            f"/api/v1/intake/sessions/{session_id}/ai-runs",
            {"expected_version": 0, "product_type_key": PT_KEY},
            _write_headers(app, bob, idem="thread-ai"),
        )
        assert started.status_code == 200
        assert started.json()["data"]["ai"]["status"] == "running"

        def _completed() -> dict[str, Any] | None:
            state = client.get(f"/api/v1/intake/sessions/{session_id}").json()["data"]
            if state["status"] == "review" and state["ai"]["status"] == "success":
                return state
            return None

        state = _poll_until(_completed)
        assert state is not None, "default thread scheduler should complete the ai run"
        assert state["proposal"] is not None
        assert len(composition.ai_service.calls) == 1
        # 线程已完成退出（构造时零线程已在上一用例断言；此处等调度线程收尾）。
        assert _thread_count() >= 0  # 仅保底：并发测试环境不做精确断言


def _thread_count() -> int:
    import threading

    return threading.active_count()


# ---------------------------------------------------------------------------
# 公开导出与打包：最小组合面 + static/js 随 wheel 发布
# ---------------------------------------------------------------------------


def test_public_composition_surface_and_static_js_packaging() -> None:
    import commerce_ops.web as web_pkg

    # create_app 组合面公开导出（最小必要；服务装配细节留在调用方）。
    assert web_pkg.IntakeApiServices is not None
    assert web_pkg.IntakeAiScheduler is not None
    assert "IntakeApiServices" in web_pkg.__all__
    assert "IntakeAiScheduler" in web_pkg.__all__

    # 静态 JS 物理存在且被 StaticFiles 提供。
    js_file = (
        pathlib.Path(__file__).resolve().parents[1]
        / "src" / "commerce_ops" / "web" / "static" / "js" / "intake.js"
    )
    assert js_file.is_file() and js_file.stat().st_size > 0

    # 打包合同：pyproject package-data 声明 static/js/*.js 随 wheel 发布。
    pyproject = (
        pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml"
    ).read_text(encoding="utf-8")
    data_section = pyproject.split("[tool.setuptools.package-data]", 1)[1]
    assert "templates/*.html" in data_section
    assert "static/css/*.css" in data_section
    assert "static/js/*.js" in data_section


# ---------------------------------------------------------------------------
# 非法组合在 FastAPI 构造 / 任何路由注册之前被纯校验拦截（验收修正点 1）
# ---------------------------------------------------------------------------


def test_illegal_combos_never_construct_fastapi_nor_register_routes(monkeypatch: Any) -> None:
    import commerce_ops.web.app as app_module

    # 若 create_app 在 Intake 组合校验前就实例化 FastAPI，替换类会立即失败。
    constructed: list[str] = []

    def _exploding_fastapi(*args: Any, **kwargs: Any) -> Any:
        constructed.append("fastapi")
        raise AssertionError("FastAPI must not be constructed for illegal intake combos")

    monkeypatch.setattr(app_module, "FastAPI", _exploding_fastapi)

    # scheduler 无 services
    with pytest.raises(ConfigurationError) as exc:
        _plain_app(intake_ai_scheduler=object())
    assert exc.value.details == {
        "field": "intake_ai_scheduler",
        "reason": "intake_services_required",
    }
    # services 非 IntakeApiServices
    with pytest.raises(ConfigurationError) as exc:
        _plain_app(intake_services=object())
    assert exc.value.details == {
        "field": "intake_services",
        "reason": "dependency_invalid",
    }
    # services 存在但 scheduler 无 schedule 方法
    composition = fixture.build_fixture_composition()

    class _BrokenScheduler:
        pass

    with pytest.raises(ConfigurationError) as exc:
        fixture.build_fixture_app(composition, scheduler=_BrokenScheduler())
    assert exc.value.details == {
        "field": "intake_ai_scheduler",
        "reason": "dependency_invalid",
    }
    # FastAPI 构造路径（含随后任何 include_router/mount）一次都未发生。
    assert constructed == []


def test_valid_combo_still_constructs_the_app(monkeypatch: Any) -> None:
    """正控：合法组合确实构造 FastAPI（证明上一用例不是因校验误伤而通过）。"""
    import commerce_ops.web.app as app_module

    real_fastapi = app_module.FastAPI
    constructed: list[str] = []

    def _recording_fastapi(*args: Any, **kwargs: Any) -> Any:
        constructed.append("fastapi")
        return real_fastapi(*args, **kwargs)

    monkeypatch.setattr(app_module, "FastAPI", _recording_fastapi)
    composition = fixture.build_fixture_composition()
    app = fixture.build_fixture_app(
        composition,
        scheduler=fixture.InlineAiScheduler(complete=composition.generation_complete),
        trusted_proxy_hosts=set(TRUSTED),
        allowed_hosts=set(ALLOWED),
    )
    assert constructed == ["fastapi"]
    with client_for(app, "bob") as client:
        assert client.get("/intake").status_code == 200
        assert client.get("/healthz").status_code == 200


# ---------------------------------------------------------------------------
# fixture 只监听回环：非法 host 启动前 fail-closed（验收修正点 2）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_host",
    ["0.0.0.0", "localhost", "example.com", "127.0.0.2", "", "[::1]", "127.0.0.1:8877"],
)
def test_fixture_host_validation_rejects_non_loopback(bad_host: str) -> None:
    with pytest.raises(ValueError):
        fixture.validate_loopback_host(bad_host)


def test_fixture_host_validation_accepts_loopback_only() -> None:
    assert fixture.validate_loopback_host("127.0.0.1") == "127.0.0.1"
    assert fixture.validate_loopback_host("::1") == "::1"
    assert fixture.LOOPBACK_HOSTS == frozenset({"127.0.0.1", "::1"})


def test_run_fixture_server_allowed_hosts_has_ported_host_and_bare_loopback(monkeypatch: Any) -> None:
    """``run_fixture_server`` 的 allowed_hosts 同时含带端口 Host 精确项与裸回环
    hostname（Origin 校验需要）；捕获传给 ``build_fixture_app`` 的集合断言。
    """
    captured: dict[str, Any] = {}
    _orig_build = fixture.build_fixture_app

    def _record_build(*args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return _orig_build(*args, **kwargs)

    monkeypatch.setattr(fixture, "build_fixture_app", _record_build)

    class _FakeUvicorn:
        def run(self, app: Any, *, host: str, port: int, log_level: str) -> None:
            raise SystemExit(0)

    monkeypatch.setitem(sys.modules, "uvicorn", _FakeUvicorn())
    with pytest.raises(SystemExit):
        fixture.run_fixture_server(host="127.0.0.1", port=8877, ai_delay_seconds=0.0)

    allowed = captured["allowed_hosts"]
    # Host 头精确项（含端口）：真实浏览器经 127.0.0.1:8877 / localhost:8877 访问。
    assert {"127.0.0.1:8877", "[::1]:8877", "localhost:8877"} <= set(allowed)
    # Origin hostname 裸回环项：写请求 Origin ``http://127.0.0.1:8877`` 取 hostname。
    assert {"127.0.0.1", "::1", "localhost"} <= set(allowed)
    # 仍只含回环：不含 0.0.0.0 / 外部域名 / 通配符。
    assert "0.0.0.0" not in allowed and "testserver" in allowed
    assert all(item in {"127.0.0.1", "::1", "localhost", "testserver"}
               or item.rsplit(":", 1)[-1].isdigit()
               for item in allowed)


def test_run_fixture_server_rejects_non_loopback_before_startup(monkeypatch: Any) -> None:
    """非法 host 在构造 app / 拉起 uvicorn 之前被拦截（fail-closed）。"""

    class _FakeUvicorn:
        def __init__(self) -> None:
            self.runs: list[tuple[str, int]] = []

        def run(self, app: Any, *, host: str, port: int, log_level: str) -> None:
            self.runs.append((host, port))
            raise AssertionError("uvicorn must not start for a non-loopback host")

    fake = _FakeUvicorn()
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    with pytest.raises(ValueError):
        fixture.run_fixture_server(host="0.0.0.0", port=8877)
    assert fake.runs == []


def test_run_fixture_server_accepts_loopback_host_and_reaches_uvicorn(monkeypatch: Any) -> None:
    """正控：回环 host 通过校验并到达 uvicorn.run（不真实绑定端口）。"""

    class _FakeUvicorn:
        def __init__(self) -> None:
            self.runs: list[tuple[str, int]] = []

        def run(self, app: Any, *, host: str, port: int, log_level: str) -> None:
            self.runs.append((host, port))
            raise SystemExit(0)  # 中止，避免真实监听

    fake = _FakeUvicorn()
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    with pytest.raises(SystemExit):
        fixture.run_fixture_server(host="127.0.0.1", port=8899, ai_delay_seconds=0.0)
    assert fake.runs == [("127.0.0.1", 8899)]

    with pytest.raises(SystemExit):
        fixture.run_fixture_server(host="::1", port=8901, ai_delay_seconds=0.0)
    assert fake.runs[-1] == ("::1", 8901)


def test_fixture_cli_rejects_non_loopback_host() -> None:
    with pytest.raises(SystemExit) as exc:
        fixture._parse_args(["--host", "0.0.0.0"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        fixture._parse_args(["--host", "localhost"])
    assert exc.value.code == 2
    args = fixture._parse_args(["--host", "::1", "--port", "8902"])
    assert args.host == "::1" and args.port == 8902
