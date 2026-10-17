"""属性辅助 UI 合成 fixture（复用渠道浏览器 fixture；仅供真实浏览器验收）。

启动（属性辅助任务为固定 fake；不调用模型，不保存文案）：

    uv run --project commerce-ops python \\
        commerce-ops/tests/fixtures/channel/attribute_assist_fixture.py --port 8886 \\
        --task-delay-seconds 18

真实浏览器入口：

    http://127.0.0.1:8886/channel/plans/new?channel_account_key=ml-account-02&product_key=calzas-rojas

在「发布内容」步骤选定官方类目并加载属性后，先填入一个可选属性，点击属性辅助，
等待状态显示后台分析后刷新页面；同一浏览器会话应恢复任务。另开一个新标签页可单独
检查人工值保护：先将 MATERIAL 手动填为自定义值，再运行属性辅助；合成建议也会提供
MATERIAL、LENGTH、WIDTH，已有人工值应保持不变。后台状态仅存于 fixture 进程内存。

该服务只监听回环，业务底座使用 browser_fixture 的真实临时 SQLite 和合成商品。
中间件为类目 Schema、证据预览及属性建议返回固定合成响应；AI 建议明确为 fake，
不调用 Provider，不写入商品或渠道发布状态。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

_TESTS_ROOT = Path(__file__).resolve().parents[2]
if str(_TESTS_ROOT) not in sys.path:
    sys.path.insert(0, str(_TESTS_ROOT))

from fixtures.channel import browser_fixture as base  # noqa: E402


CATEGORY_ID = base.CATEGORY_ML
PARIS_FAMILY_ID = "00000000-0000-4000-8000-000000000140"
PARIS_LEAF_ID = "00000000-0000-4000-8000-000000000141"
ATTRIBUTE_SCHEMA = [
    {
        "attribute_id": "MATERIAL", "name": "Material", "required": False,
        "hierarchy": "ITEM", "allow_variations": False,
        "value_type": "string", "allow_custom_value": True,
        "domain": ["Algodón", "Poliéster"],
    },
    {
        "attribute_id": "PATTERN_NAME", "name": "Patrón", "required": False,
        "hierarchy": "CHILD_PK", "allow_variations": False,
        "value_type": "string", "allow_custom_value": True,
        "domain": ["Rayas", "Lunares"],
    },
    {
        "attribute_id": "LENGTH", "name": "Largo", "required": False,
        "hierarchy": "CHILD_DEPENDENT", "allow_variations": False,
        "value_type": "number_unit", "allow_custom_value": True,
        "domain": None, "allowed_units": ["cm"], "default_unit": "cm", "value_max_length": 32,
    },
    {
        "attribute_id": "WIDTH", "name": "Ancho", "required": False,
        "hierarchy": "CHILD_DEPENDENT", "allow_variations": False,
        "value_type": "number_unit", "allow_custom_value": True,
        "domain": None, "allowed_units": ["cm"], "default_unit": "cm", "value_max_length": 32,
    },
    {
        "attribute_id": "COLOR", "name": "Color", "required": True,
        "hierarchy": "CHILD_PK", "allow_variations": False,
        "value_type": "string", "allow_custom_value": True,
        "domain": ["Rojo", "Azul", "Negro"],
    },
    {
        "attribute_id": "SIZE", "name": "Talla", "required": True,
        "hierarchy": "CHILD_DEPENDENT", "allow_variations": False,
        "value_type": "enum", "allow_custom_value": False,
        "domain": ["S", "M", "L"],
    },
    {
        "attribute_id": "SALE_FORMAT", "name": "Formato de venta", "required": False,
        "hierarchy": "CHILD_PK", "allow_variations": False,
        "value_type": "string", "allow_custom_value": False, "domain": ["Pack", "Unidad"],
    },
    {
        "attribute_id": "UNITS_PER_PACK", "name": "Unidades por pack", "required": False,
        "hierarchy": "CHILD_PK", "allow_variations": False,
        "value_type": "number_unit", "allow_custom_value": True,
        "domain": None, "allowed_units": [], "default_unit": None, "value_max_length": 8,
    },
]
PARIS_PRODUCT_SCHEMA = [
    {"attribute_id": "MATERIAL", "name": "Material", "required": False,
     "hierarchy": "ITEM", "allow_variations": False, "value_type": "string",
     "allow_custom_value": True, "domain": None},
    {"attribute_id": "LENGTH", "name": "Largo", "required": False,
     "hierarchy": "ITEM", "allow_variations": False, "value_type": "number_unit",
     "allow_custom_value": True, "domain": None, "allowed_units": ["cm"],
     "default_unit": "cm", "value_max_length": 32},
]
PARIS_VARIANT_SCHEMA = [
    {"attribute_id": "COLOR", "name": "Color", "required": True,
     "hierarchy": "CHILD_PK", "allow_variations": True, "value_type": "enum",
     "allow_custom_value": False, "domain": ["Rojo", "Azul"]},
    {"attribute_id": "SIZE", "name": "Talla", "required": True,
     "hierarchy": "CHILD_DEPENDENT", "allow_variations": True, "value_type": "enum",
     "allow_custom_value": False, "domain": ["S", "M"]},
]


def build_app(*, port: int = 8886, actor: str = "peter",
              copy_mode: str = "success", price_mode: str = "success",
              task_delay_seconds: float = 18) -> tuple[Any, base.ChannelFixtureComposition]:
    """构建回环浏览器 App；返回 composition 供调用方关闭临时 SQLite。"""
    base.validate_fixture_environment()
    composition = base.build_fixture_composition()
    app = base.build_fixture_app(
        composition,
        allowed_hosts={
            "127.0.0.1", "::1", "localhost", f"127.0.0.1:{port}",
            f"[::1]:{port}", f"localhost:{port}", "testserver",
        },
    )
    # Real page JS speaks the task API. Keep this test-only in-memory endpoint behind
    # create_app's normal SecurityMiddleware (the response middleware below is only
    # used for unrelated, fixed GET/provider fakes).
    tasks_by_id: dict[str, dict[str, Any]] = {}
    tasks_by_request_key: dict[str, str] = {}

    def optional_attributes_result(*, paris: bool = False) -> dict[str, Any]:
        return {
            "attributes": ({"MATERIAL": "Algodón sintético", "LENGTH": "55 cm"} if paris else
                            {"MATERIAL": "Algodón sintético", "LENGTH": "55 cm", "WIDTH": "35 cm"}),
            "variant_attributes": {} if paris else {
                "STD": {"PATTERN_NAME": "Rayas", "COLOR": "Rojo rayas"},
                "ROJ": {"PATTERN_NAME": "Lunares", "COLOR": "Rojo lunares"},
            },
            "unfilled_attributes": {}, "unfilled_variant_attributes": {},
            "review_required_attributes": (["MATERIAL", "LENGTH"] if paris else ["MATERIAL", "LENGTH", "WIDTH"]),
            "review_required_variant_attributes": ({} if paris else {
                "STD": ["PATTERN_NAME"], "ROJ": ["PATTERN_NAME"]}),
            "prompt_revision": "fixture-async-attribute-assist-v1",
            "fixture_notice": "合成 fake AI 响应；未调用模型服务或写入商品/渠道。",
            "ai_run": {"status": "succeeded", "provider": "fixture", "model": "synthetic"},
        }

    async def submit_optional_attributes_task(request: Request):
        if request.state.actor != actor:
            return JSONResponse({"error": {"code": "forbidden", "message": "fixture actor mismatch"}},
                                status_code=403)
        payload = await request.json()
        request_key = payload.get("request_key") if isinstance(payload, dict) else None
        if not isinstance(request_key, str) or request_key != request.state.idempotency_key:
            return JSONResponse({"error": {"code": "invalid_argument", "message": "fixture request key mismatch"}},
                                status_code=400)
        task_id = tasks_by_request_key.get(request_key)
        if task_id is None:
            now = datetime.now(timezone.utc)
            task_id = f"fixture-task-{uuid.uuid4().hex}"
            tasks_by_request_key[request_key] = task_id
            tasks_by_id[task_id] = {
                "task_id": task_id, "request_key": request_key,
                "channel_account_key": payload.get("channel_account_key"),
                "source_revision_id": payload.get("source_revision_id"),
                "hero_version_id": payload.get("hero_version_id") or "",
                "created_at": now.isoformat(), "updated_at": now.isoformat(),
                "deadline_at": (now + timedelta(minutes=3)).isoformat(),
                "ready_at": time.monotonic() + task_delay_seconds,
                "status": "pending", "result": optional_attributes_result(
                    paris=payload.get("channel_account_key") == base.ACCOUNT_PARIS),
            }
        task = tasks_by_id[task_id]
        return JSONResponse({"data": {
            "task_id": task_id, "status": task["status"], "created_at": task["created_at"],
            "source_revision_id": task["source_revision_id"], "deadline_at": task["deadline_at"],
        }}, status_code=202)

    async def get_optional_attributes_task(request: Request, task_id: str, channel_account_key: str):
        if request.state.actor != actor:
            return JSONResponse({"error": {"code": "forbidden", "message": "fixture actor mismatch"}},
                                status_code=403)
        task = tasks_by_id.get(task_id)
        if task is None or task["channel_account_key"] != channel_account_key:
            return JSONResponse({"error": {"code": "not_found", "message": "fixture task not found"}},
                                status_code=404)
        status = "succeeded" if time.monotonic() >= task["ready_at"] else "running"
        task["status"] = status
        task["updated_at"] = datetime.now(timezone.utc).isoformat()
        return JSONResponse({"data": {
            "task_id": task_id, "status": status, "created_at": task["created_at"],
            "updated_at": task["updated_at"], "source_revision_id": task["source_revision_id"],
            "hero_version_id": task["hero_version_id"], "deadline_at": task["deadline_at"],
            **({"result": task["result"]} if status == "succeeded" else {}),
        }})

    async def synthetic_paris_publish_context(request: Request, product_key: str):
        if request.state.actor != actor:
            return JSONResponse({"error": {"code": "forbidden", "message": "fixture actor mismatch"}}, status_code=403)
        return JSONResponse({"data": {"product_key": product_key, "channel_account_key": base.ACCOUNT_PARIS,
            "listings": [], "sources": []}})

    async def synthetic_category_recommendation(request: Request):
        if request.state.actor != actor:
            return JSONResponse({"error": {"code": "forbidden", "message": "fixture actor mismatch"}}, status_code=403)
        payload = await request.json()
        revision = payload.get("source_revision_id", "")
        terms = payload.get("search_terms", [])
        terms = [term for term in terms if isinstance(term, str)] if isinstance(terms, list) else []
        if payload.get("channel_account_key") == base.ACCOUNT_PARIS:
            candidate = {"family_id": PARIS_FAMILY_ID, "family_name": "Familia sintética de calzas",
                "category_id": PARIS_LEAF_ID, "category_name": "Calzas de prueba",
                "official_path": "Ropa › Mujer › Calzas", "source_search_terms": terms}
            recommendation = {"recommended_family_id": PARIS_FAMILY_ID,
                "recommended_family_name": candidate["family_name"], "recommended_category_id": PARIS_LEAF_ID,
                "reason": "Candidato sintético para verificar el flujo de recuperación.", "uncertainties": []}
            extra = {"family_selection": {"status": "success", "selected_count": 1,
                        "selected_family_ids": [PARIS_FAMILY_ID]},
                "family_tree_results": [{"family_id": PARIS_FAMILY_ID, "status": "success", "candidate_count": 1}],
                "omissions": {}}
        else:
            candidate = {"category_id": CATEGORY_ID, "name": "Calzas de prueba", "path_status": "verified",
                "path_from_root": [{"name": "Ropa"}, {"name": "Mujer"}, {"name": "Calzas de prueba"}],
                "source_search_terms": terms}
            recommendation = {"recommended_category_id": CATEGORY_ID,
                "reason": "Candidato sintético para verificar el flujo de recuperación.", "uncertainties": []}
            extra = {}
        return JSONResponse({"data": {"source_revision_id": revision, "candidates": [candidate],
            "search_results": [{"search_term": term, "status": "success"} for term in terms],
            "recommendation": recommendation, **extra}})

    async def synthetic_paris_category_schema(request: Request, category_id: str):
        if request.state.actor != actor:
            return JSONResponse({"error": {"code": "forbidden", "message": "fixture actor mismatch"}}, status_code=403)
        if category_id != PARIS_FAMILY_ID:
            return JSONResponse({"error": {"code": "not_found", "message": "synthetic Paris family not found"}}, status_code=404)
        return JSONResponse({"data": {"category_id": PARIS_FAMILY_ID,
            "retrieved_at": composition.clock.now().isoformat(), "attributes": PARIS_PRODUCT_SCHEMA}})

    async def synthetic_paris_categories(request: Request, family_id: str):
        if request.state.actor != actor:
            return JSONResponse({"error": {"code": "forbidden", "message": "fixture actor mismatch"}}, status_code=403)
        if family_id != PARIS_FAMILY_ID:
            return JSONResponse({"error": {"code": "not_found", "message": "synthetic Paris family not found"}}, status_code=404)
        return JSONResponse({"data": {"family_id": PARIS_FAMILY_ID,
            "retrieved_at": composition.clock.now().isoformat(), "categories": [{
                "category_id": PARIS_LEAF_ID, "name": "Calzas de prueba",
                "path": "Ropa › Mujer › Calzas de prueba", "is_selectable": True,
            }]}})

    async def synthetic_paris_variant_attributes(request: Request, family_id: str):
        if request.state.actor != actor:
            return JSONResponse({"error": {"code": "forbidden", "message": "fixture actor mismatch"}}, status_code=403)
        if family_id != PARIS_FAMILY_ID:
            return JSONResponse({"error": {"code": "not_found", "message": "synthetic Paris family not found"}}, status_code=404)
        return JSONResponse({"data": {"category_id": PARIS_FAMILY_ID,
            "retrieved_at": composition.clock.now().isoformat(), "attributes": PARIS_VARIANT_SCHEMA}})

    app.add_api_route("/api/v1/channel/ai/optional-attributes/tasks", submit_optional_attributes_task,
                      methods=["POST"], include_in_schema=False)
    app.add_api_route("/api/v1/channel/ai/optional-attributes/tasks/{task_id}", get_optional_attributes_task,
                      methods=["GET"], include_in_schema=False)
    app.add_api_route("/api/v1/channel/products/{product_key}/publish-context/paris-account-01",
                      synthetic_paris_publish_context, methods=["GET"], include_in_schema=False)
    app.add_api_route("/api/v1/channel/ai/category-recommendation", synthetic_category_recommendation,
                      methods=["POST"], include_in_schema=False)
    app.add_api_route("/api/v1/channel/categories/{category_id}/attributes", synthetic_paris_category_schema,
                      methods=["GET"], include_in_schema=False)
    app.add_api_route("/api/v1/channel/paris/families/{family_id}/categories", synthetic_paris_categories,
                      methods=["GET"], include_in_schema=False)
    app.add_api_route("/api/v1/channel/paris/families/{family_id}/variant-attributes",
                      synthetic_paris_variant_attributes, methods=["GET"], include_in_schema=False)
    # create_app registers the production channel router before returning. FastAPI
    # checks routes in order, so appended fixture routes never win a duplicate
    # path; the request reached the real provider-backed endpoint instead. Move
    # these narrowly scoped fakes ahead of the included routers while retaining
    # the app's middleware stack and the fixture actor/idempotency checks above.
    fixture_endpoints = {submit_optional_attributes_task, get_optional_attributes_task,
        synthetic_paris_publish_context, synthetic_category_recommendation,
        synthetic_paris_category_schema, synthetic_paris_categories, synthetic_paris_variant_attributes}
    fixture_routes = [route for route in app.router.routes
                      if getattr(route, "endpoint", None) in fixture_endpoints]
    if len(fixture_routes) != len(fixture_endpoints):
        raise RuntimeError("attribute-assist fixture routes were not registered")
    app.router.routes[:] = [route for route in app.router.routes if route not in fixture_routes]
    app.router.routes[1:1] = fixture_routes

    @app.middleware("http")
    async def synthetic_attribute_responses(request: Request, call_next):
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/channel/prices" and price_mode == "failure":
            return JSONResponse({"error": {"code": "fixture_price_save_failed",
                "message": "Fixture fake price save failure; no channel or inventory write was made."}}, status_code=503)
        if request.method == "GET" and path.startswith("/api/v1/products/") and path.endswith("/sales-packagings"):
            return JSONResponse({"data": {"items": [{
                "packaging_id": "fixture-pack-12", "version": 1, "active": True,
                "kind": "uniform", "units_per_sale": 12,
                "internal_skus": [base.SKU_STD, base.SKU_ROJ], "hero_version_id": "",
            }]}})
        if request.method == "GET" and path.endswith(f"/categories/{CATEGORY_ID}/attributes"):
            return JSONResponse({"data": {
                "category_id": CATEGORY_ID,
                "retrieved_at": composition.clock.now().isoformat(),
                "attributes": ATTRIBUTE_SCHEMA,
            }})
        if request.method == "POST" and path == "/api/v1/channel/ai/attribute-evidence-preview":
            payload = await request.json()
            return JSONResponse({"data": {
                "mode": "text",
                "source_revision_id": payload.get("source_revision_id", ""),
                "evidence_preview_id": "fixture-attribute-preview",
                "claims": [], "excluded_count": 0,
            }})
        if request.method == "POST" and path == "/api/v1/channel/ai/optional-attributes":
            return JSONResponse({"data": {
                "attributes": {"SALE_FORMAT": "Unidad", "LENGTH": "55 cm", "WIDTH": "35 cm"},
                "variant_attributes": {
                    "STD": {"PATTERN_NAME": "Rayas", "COLOR": "Rojo rayas"},
                    "ROJ": {"PATTERN_NAME": "Lunares", "COLOR": "Rojo lunares"},
                },
                "unfilled_attributes": {}, "unfilled_variant_attributes": {},
                "review_required_attributes": ["LENGTH", "WIDTH"],
                "review_required_variant_attributes": {"STD": ["PATTERN_NAME"], "ROJ": ["PATTERN_NAME"]},
                "prompt_revision": "fake-attribute-assist-v1",
                "fixture_notice": "合成 fake AI 响应；未调用模型服务。",
            }})
        if request.method == "POST" and path == "/api/v1/channel/ai/listing-copy":
            payload = await request.json()
            if copy_mode == "failure":
                return JSONResponse({"error": {"code": "fixture_unavailable",
                    "message": "Fixture fake listing-copy failure; no provider was called."}}, status_code=503)
            return JSONResponse({"data": {
                "title": "Calzas deportivas de prueba por SKU",
                "description": "Descripción sintética para verificar la propuesta editable; no describe datos reales.",
                "source_revision_id": payload.get("source_revision_id", ""),
                "packaging_id": payload.get("packaging_id"),
                "packaging_version": payload.get("packaging_version"),
                "warnings": ["Fixture: respuesta AI sintética; no llama al proveedor ni guarda cambios."],
            }})
        return await call_next(request)

    return base.demo_identity_app(app, actor=actor), composition


def run(*, host: str = "127.0.0.1", port: int = 8886, actor: str = "peter",
        copy_mode: str = "success", price_mode: str = "success",
        task_delay_seconds: float = 18) -> None:
    host = base.validate_loopback_host(host)
    app, composition = build_app(port=port, actor=actor, copy_mode=copy_mode, price_mode=price_mode,
                                 task_delay_seconds=task_delay_seconds)
    import uvicorn

    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    finally:
        composition.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="属性辅助浏览器合成 fixture（仅回环）")
    parser.add_argument("--host", default="127.0.0.1", choices=sorted(base.LOOPBACK_HOSTS))
    parser.add_argument("--port", type=int, default=8886)
    parser.add_argument("--actor", default="peter", choices=sorted(base.DEMO_USERS))
    parser.add_argument("--copy-mode", default="success", choices=("success", "failure"),
                        help="listing-copy 固定合成响应模式；success/failure 均为 fake")
    parser.add_argument("--price-mode", default="success", choices=("success", "failure"),
                        help="渠道售价保存合成响应模式；failure 为 fake 503，不触发真实写入")
    parser.add_argument("--task-delay-seconds", type=float, default=18,
                        help="属性辅助 fake task 成功前延迟秒数，范围 0-120")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    if not 0 <= args.task_delay_seconds <= 120:
        raise SystemExit("--task-delay-seconds must be between 0 and 120")
    run(host=args.host, port=args.port, actor=args.actor, copy_mode=args.copy_mode,
        price_mode=args.price_mode, task_delay_seconds=args.task_delay_seconds)
