from __future__ import annotations

from pathlib import Path
import sys

from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source
from commerce_ops.cli import web as cli_web
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE


def test_real_runtime_machine_discovery_includes_product_structure_routes(tmp_path):
    tests_dir = Path(__file__).parent
    sys.path.insert(0, str(tests_dir))
    try:
        import test_cli_web_serve as web_tests
    finally:
        sys.path.remove(str(tests_dir))
    from commerce_ops.cli import intake_settings
    from commerce_ops.web import create_app

    config = web_tests._config(tmp_path, "product-structure-composition")
    settings = intake_settings.resolve_intake_production_settings({
        web_tests.ENV_INTAKE_BASE_URL: web_tests._GOOD_BASE_URL,
        web_tests.ENV_INTAKE_MODEL: web_tests._GOOD_MODEL,
        web_tests.ENV_INTAKE_CREDENTIAL_REF: web_tests._GOOD_REF,
    })
    received = {}
    runner_apps = []

    def create_and_capture(**kwargs):
        received.update(kwargs)
        return create_app(**kwargs)

    cli_web.serve(
        config,
        csrf_secret=web_tests._CSRF,
        allowed_hosts={"testserver", MACHINE_HOST},
        trusted_proxy_hosts={"testclient"},
        intake_settings=settings,
        app_factory=create_and_capture,
        runner=lambda app, **_kwargs: runner_apps.append(app),
    )

    assert received["product_structure"] is not None
    assert len(runner_apps) == 1
    app = runner_apps[0]
    machine_identity = received["machine_identity"]
    issued = machine_identity.issue(
        context=ExecutionContext(
            actor="synthetic-admin", source=Source.CLI,
            capabilities=frozenset({Capability.ADMIN}),
        ),
        name="product-size-composition-test", role=Role.EDITOR,
        scopes={"product.structure.read", "product.sizes.write"},
        expires_in_seconds=600, reason="synthetic composition test",
    )
    headers = {
        "Host": MACHINE_HOST,
        TRANSPORT_HEADER: TRANSPORT_VALUE,
        "Authorization": f"Bearer {issued.token}",
    }

    with TestClient(app) as client:
        discovered = client.get("/machine/v1/capabilities", headers=headers)
        assert discovered.status_code == 200, discovered.text
        operations = {
            item["name"]: item for item in discovered.json()["data"]["operations"]
            if isinstance(item, dict) and "name" in item
        }
        assert {name for name in operations if name.startswith("products.")} == {
            "products.structure_options", "products.configure_sizes",
        }
        schema = operations["products.configure_sizes"]["input_schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) >= {
            "expected_revision_id", "source_variant_ids", "sizes", "hero_version_id",
        }

    route_contexts = []
    for registered in app.routes:
        contexts_factory = getattr(registered, "effective_route_contexts", None)
        if callable(contexts_factory):
            route_contexts.extend(contexts_factory())
        elif hasattr(registered, "endpoint"):
            route_contexts.append(registered)
    names = [getattr(route, "name", None) for route in route_contexts]
    assert names.count("product-structure:options") == 1
    assert names.count("product-structure:configure_sizes") == 1
    routes_by_name = {route.name: route for route in route_contexts if getattr(route, "name", None)}
    assert routes_by_name["machine.products.structure_options"].endpoint is routes_by_name[
        "product-structure:options"
    ].endpoint
    assert routes_by_name["machine.products.configure_sizes"].endpoint is routes_by_name[
        "product-structure:configure_sizes"
    ].endpoint
