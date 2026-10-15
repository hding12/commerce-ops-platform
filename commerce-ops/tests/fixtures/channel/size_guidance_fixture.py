"""发布页尺码引导浏览器 fixture。

只用临时 SQLite、商品/渠道合成状态、fake AI 与 loopback fake grid adapter。
尺码表管理仍走真实 ``SizeGridManagement`` 和 SQLite draft/operation store；suggest
走真实 ``ChannelSizeGridGuidanceService`` / HTTP schema；测量端点使用符合正式 JSON
投影的合成服务，以可见的 revision 变化演示 CAS 刷新，不访问正式商品或模型。

启动：

    COMMERCE_OPS_DATA_ROOT=/private/tmp/size-guidance-data \\
    COMMERCE_OPS_SECRETS_ROOT=/private/tmp/size-guidance-secrets \\
    UV_CACHE_DIR=/private/tmp/size-guidance-uv-cache \\
    uv run --project commerce-ops python \\
      commerce-ops/tests/fixtures/channel/size_guidance_fixture.py --port 8898

打开 ``http://127.0.0.1:8898/channel/plans/pln-size-guidance-source``。
加 ``--create-mode unknown`` 可演示远端已创建、响应未知后的只读对账恢复。
``--grid-scenario optional`` 演示类目不要求尺码表；``--grid-scenario existing`` 提供可匹配的合成表。
"""

from __future__ import annotations

import argparse
import atexit
import hashlib
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

_SRC_ROOT = Path(__file__).resolve().parents[3] / "src"
_TEST_ROOT = Path(__file__).resolve().parents[2]
for _path in (str(_SRC_ROOT), str(_TEST_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from commerce_ops.application.ai import AiCapability, AiRunResult, AiRunStatus, ProfileSnapshot, ProviderKind  # noqa: E402
from commerce_ops.application.channel.optional_attributes import OptionalAttributeInputSnapshot  # noqa: E402
from commerce_ops.application.channel.size_grid_guidance import ChannelSizeGridGuidanceService  # noqa: E402
from commerce_ops.application.channel.size_grid_management import SizeGridManagement  # noqa: E402
from commerce_ops.application.contracts import ConflictError, ExecutionContext  # noqa: E402
from commerce_ops.application.product.size_measurements import SizeMeasurementsCommand, SizeMeasurementsView  # noqa: E402
from core.v2.size_measurements import records_from_public, records_to_public  # noqa: E402
from commerce_ops.infrastructure.sqlite.size_grid_management import SQLiteSizeGridManagementStore  # noqa: E402
from commerce_ops.web import FixedUserAccessResolver, create_app  # noqa: E402
from fixtures.channel import browser_fixture as channel  # noqa: E402
from support.sales_packaging_channel_fixture import (  # noqa: E402
    SyntheticBoundHeroQuery,
    SyntheticPackagingService,
)
from support.size_grid_browser_fixture import SyntheticSizeGridPort  # noqa: E402


_NOW = datetime(2026, 10, 15, tzinfo=timezone.utc)
SOURCE_PLAN = "pln-size-guidance-source"
NEW_REVISION = "rev-rojas-size-measured"


class FixtureMeasurements:
    """Exact public measurement projection with one explicit synthetic Revision save."""

    def __init__(self, composition: channel.ChannelFixtureComposition) -> None:
        self.composition = composition
        self.records: list[dict[str, Any]] = []

    @property
    def revision_id(self) -> str:
        return str(self.composition.products[channel.PRODUCT_ROJAS]["revision_id"])

    def _sku_options(self) -> list[dict[str, object]]:
        product = self.composition.products[channel.PRODUCT_ROJAS]
        return [
            {"internal_sku": sku, "variant_key": product["variants"][sku][0], "active": True}
            for sku in product["skus"]
        ]

    def get(self, product_key: str, context: ExecutionContext) -> SizeMeasurementsView:
        if product_key != channel.PRODUCT_ROJAS:
            raise KeyError("synthetic measurement product not found")
        return SizeMeasurementsView(
            revision_id=self.revision_id,
            records=records_from_public(self.records),
            sku_options=tuple(self._sku_options()),
        )

    def update(self, command: SizeMeasurementsCommand, context: ExecutionContext) -> dict[str, object]:
        if command.product_key != channel.PRODUCT_ROJAS:
            raise KeyError("synthetic measurement product not found")
        if command.expected_revision_id != self.revision_id:
            raise ConflictError("the synthetic product revision changed", details={"reason": "revision_conflict"})
        if not command.records:
            raise ValueError("fixture requires at least one user-confirmed measurement record")
        next_revision = NEW_REVISION
        self._record_revision(next_revision, command.change_reason, context.actor)
        self.records = records_to_public(command.records)
        self.composition.products[channel.PRODUCT_ROJAS]["revision_id"] = next_revision
        self.composition.products[channel.PRODUCT_ROJAS]["revision_number"] += 1
        return {"revision_id": next_revision, "records": self.records, "replayed": False}

    def _record_revision(self, revision_id: str, reason: str, actor: str) -> None:
        """Mirror the authoritative revision FK row so real channel commands can bind it."""
        composition = self.composition
        previous = str(composition.products[channel.PRODUCT_ROJAS]["revision_id"])
        revision_number = int(composition.products[channel.PRODUCT_ROJAS]["revision_number"]) + 1
        mutation_id = "mutation-size-guidance-measurement"
        timestamp = _NOW.isoformat()
        digest = hashlib.sha256(f"{previous}:{reason}".encode()).hexdigest()
        conn = composition.database.connect()
        try:
            with composition.database.transaction(conn):
                conn.execute(
                    "INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key, "
                    "payload_ref, created_at, updated_at, completed_at, needs_review_reason) "
                    "VALUES (?, 'product.size-measurements.update', 'completed', ?, NULL, ?, ?, ?, NULL)",
                    (mutation_id, mutation_id, timestamp, timestamp, timestamp),
                )
                conn.execute(
                    "INSERT INTO product_revisions (revision_id, product_key, revision_number, parent_revision_id, "
                    "product_sha256, media_manifest_sha256, mutation_id, changed_by, change_reason, "
                    "restored_from_revision_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                    (revision_id, channel.PRODUCT_ROJAS, revision_number, previous, digest,
                     hashlib.sha256(b"size-guidance-fixture-media-manifest").hexdigest(),
                     mutation_id, actor, reason, timestamp),
                )
        finally:
            conn.close()


class FixtureTextInputs:
    def __init__(self, composition: channel.ChannelFixtureComposition) -> None:
        self.composition = composition

    def load_text(self, context: ExecutionContext, *, product_key: str,
                  source_revision_id: str, hero_version_id: str | None = None) -> OptionalAttributeInputSnapshot:
        product = self.composition.products[product_key]
        if product["revision_id"] != source_revision_id:
            raise ConflictError("synthetic product revision changed", details={"reason": "revision_conflict"})
        safe = {
            "product": {"product_name": product["name"], "product_type_key": product["type_key"],
                        "facts": [{"field": key, "value": value} for key, value in product["facts"].items()]},
            "variants": [{"variant_key": product["variants"][sku][0],
                          "dimensions": product["variants"][sku][1]} for sku in product["skus"]],
        }
        return OptionalAttributeInputSnapshot(source_revision_id=source_revision_id,
            hero_version_id="", context=safe, media=())


class FixtureAccounts:
    def __init__(self, composition: channel.ChannelFixtureComposition) -> None:
        self.composition = composition

    def get_account(self, context: ExecutionContext, channel_account_key: str) -> Any:
        account = self.composition.query.get_account(context, channel_account_key)
        if account is None:
            raise KeyError("synthetic channel account not found")
        return account


class FixtureRevisions:
    def __init__(self, measurements: FixtureMeasurements) -> None:
        self.measurements = measurements

    def latest(self, product_key: str) -> object | None:
        if product_key != channel.PRODUCT_ROJAS:
            return None
        return SimpleNamespace(revision_id=self.measurements.revision_id)


class FixtureSizeGuidanceAi:
    """Deterministic proposal derived only from sources the real service supplied."""

    def __init__(self) -> None:
        self.calls = 0

    def run(self, request: Any, *, timeout_seconds: float) -> AiRunResult:
        self.calls += 1
        sources = request.context.get("sources", []) if isinstance(request.context, dict) else []
        numeric_min = next((source for source in sources if source.get("source_id", "").endswith("_minimum")), None)
        numeric_max = next((source for source in sources if source.get("source_id", "").endswith("_maximum")), None)
        size = next((source for source in sources if source.get("source_id", "").endswith("_size")), None)
        suggestions: list[dict[str, str]] = []
        for field_id, source, bound in (
            ("WAIST_FROM", numeric_min, "minimum"), ("WAIST_TO", numeric_max, "maximum"),
            ("SIZE", size, "size_label"),
        ):
            if not isinstance(source, dict):
                continue
            value = source.get(bound)
            if value is None and field_id == "SIZE":
                value = source.get("value") or source.get("size_label")
            if value is None:
                continue
            suggestions.append({"sku_ref": source.get("sku_ref", "sku_1"), "field_id": field_id,
                "source_id": source["source_id"], "value": str(value), "assumption": ""})
        proposal = {"suggestions": suggestions, "assumptions": []}
        return AiRunResult(run_id=request.run_id, profile=request.profile,
            status=AiRunStatus.SUCCESS, proposal=proposal, started_at=_NOW, finished_at=_NOW)


class FixtureRevisionPackaging(SyntheticPackagingService):
    def __init__(self, composition: channel.ChannelFixtureComposition) -> None:
        super().__init__()
        self.composition = composition

    def list(self, product_key: object, context: ExecutionContext) -> dict[str, object]:
        result = super().list(product_key, context)
        if str(product_key) != channel.PRODUCT_ROJAS or not result.get("items"):
            return result
        revision = self.composition.products[channel.PRODUCT_ROJAS]["revision_id"]
        result["current_product_revision_id"] = revision
        for item in result["items"]:
            item["unit_basis_revision_id"] = revision
            item["basis_evidence"]["product_revision_id"] = revision
        return result


class FixtureSizeGridPort(SyntheticSizeGridPort):
    def __init__(self, *, create_mode: str, grid_scenario: str) -> None:
        super().__init__()
        if create_mode not in {"success", "unknown"}:
            raise ValueError("create_mode must be success or unknown")
        if grid_scenario not in {"required", "optional", "existing"}:
            raise ValueError("grid_scenario must be required, optional, or existing")
        self.create_mode = create_mode
        self.grid_scenario = grid_scenario
        self.unknown_sent = False
        if grid_scenario == "existing":
            super().create_size_grid(None, super().preview_size_grid(
                None, channel.CATEGORY_ML, name="Tabla de ejemplo existente",
                template_attributes={"GENDER": "fixture-female"},
                rows=[{"SIZE": "S", "WAIST_FROM": {"value": 68, "unit": "cm"},
                       "WAIST_TO": {"value": 72, "unit": "cm"}}],
                measure_type="BODY_MEASURE"))

    def size_grid_schema(self, account: Any, category_id: str,
                         *, template_attributes: dict[str, Any] | None = None) -> dict[str, Any]:
        result = super().size_grid_schema(account, category_id, template_attributes=template_attributes)
        if self.grid_scenario == "optional":
            result["required"] = False
        return result

    def create_size_grid(self, account: Any, preview: dict[str, Any]) -> dict[str, Any]:
        result = super().create_size_grid(account, preview)
        if self.create_mode == "unknown" and not self.unknown_sent:
            self.unknown_sent = True
            raise TimeoutError("synthetic response lost after grid creation")
        return result


def _profile() -> ProfileSnapshot:
    return ProfileSnapshot(profile_key="fixture-size-grid-guidance", task_type="size-guidance",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE, base_url="https://example.invalid/v1",
        model="synthetic-fixture", prompt_version="size-guidance.v1", schema_version="size-guidance.v1",
        capabilities=(AiCapability.TEXT,), credential_ref="synthetic-never-resolved")


def _seed_packaged_source(composition: channel.ChannelFixtureComposition,
                          packaging: FixtureRevisionPackaging) -> None:
    composition.commands._sales_packaging = packaging
    composition.hero_query = SyntheticBoundHeroQuery(composition.hero_query)
    composition.commands.create_plan_draft(
        channel._ctx("bob", idempotency_key="fixture-size-guidance-source"),
        plan_id=SOURCE_PLAN, channel_account_key=channel.ACCOUNT_ML,
        product_key=channel.PRODUCT_ROJAS, source_revision_id=channel.REVISION_ROJAS,
        listing_mode=channel.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(channel.PlanMember(internal_sku=channel.SKU_STD, variant_key="STD", price_clp=23990,
            publish_quantity=2, units_per_sale=3, seller_sku=None),),
        content=channel.ListingContent(category_id=channel.CATEGORY_ML,
            title="Calzas demo 3 pack", description="Descripción preservada para el nuevo borrador.",
            attributes={"COLOR": "rojo", "MARCA": "Sporty"}),
        hero_version_refs=(channel.HERO_ML_1,), packaging_id="pkg-rojas-3", packaging_version=1,
        adapter_version=channel.ML_VERSION[0], rules_version=channel.ML_VERSION[1],
        schema_version=channel.ML_VERSION[2], created_at=channel.t(1800),
    )


def build_fixture(*, port: int = 8898, create_mode: str = "success",
                  grid_scenario: str = "required") -> tuple[Any, channel.ChannelFixtureComposition]:
    channel.validate_fixture_environment()
    composition = channel.build_fixture_composition()
    port_adapter = FixtureSizeGridPort(create_mode=create_mode, grid_scenario=grid_scenario)
    # Hide the base channel fixture's sample remote chart so this scenario starts in
    # the intended no-existing-grid state. The endpoint still runs through the real
    # Bridge and typed SizeGridResult projection.
    def synthetic_channel_grid_schema(account: Any, category_id: str, gender: str | None = None,
                                 grid_id: str | None = None) -> channel.ChannelResult:
        required = grid_scenario != "optional"
        grids = []
        if grid_scenario == "existing":
            grids = [{"grid_id": grid["grid_id"], "name": grid["name"],
                "domain_id": grid["domain_id"], "site_id": grid["site_id"],
                "measure_type": grid["measure_type"], "filters": {"GENDER": "Mujer"},
                "rows": [{"row_id": row["row_id"], "size": row["size"],
                    "filtrable_size": None,
                    "measurements": {field: values[0]["name"] for field, values in row["measurements"].items()}}
                    for row in grid["rows"]]} for grid in port_adapter.grids.values()]
        return channel.ChannelResult({"category_id": category_id, "domain_id": "MLC-FIXTURE_SHORTS",
            "enabled": True, "required": required,
            "static_required_attribute_ids": ["SIZE_GRID_ID", "SIZE_GRID_ROW_ID"] if required else [],
            "grids": grids,
            "retrieved_at": _NOW.isoformat()})
    composition.adapters[channel.Channel.MERCADO_LIBRE].get_size_grid_schema = synthetic_channel_grid_schema
    measurements = FixtureMeasurements(composition)
    packaging = FixtureRevisionPackaging(composition)
    _seed_packaged_source(composition, packaging)

    class FixtureGridGate:
        def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
            composition.gate.require_write_allowed(context, operation)

        def require_write_allowed_in_transaction(self, context: ExecutionContext, operation: str,
                                                 connection: object) -> None:
            self.require_write_allowed(context, operation)

    grid_gate = FixtureGridGate()
    grid_management = SizeGridManagement(
        port_adapter, SQLiteSizeGridManagementStore(composition.database, grid_gate),
        composition.store, grid_gate, related_products=composition.query,
    )
    guidance_ai = FixtureSizeGuidanceAi()
    revisions = FixtureRevisions(measurements)
    guidance = ChannelSizeGridGuidanceService(
        ai=guidance_ai, profile=_profile(), accounts=FixtureAccounts(composition),
        inputs=FixtureTextInputs(composition), measurements=measurements,
        grids=grid_management, revisions=revisions, evidence=None,
        run_id_factory=lambda now: f"fixture-size-run-{guidance_ai.calls + 1}",
        clock=lambda: _NOW, timeout_seconds=5,
    )
    from dataclasses import replace
    bundle = replace(composition.channel_bundle(), size_grid_management=grid_management,
                     size_grid_guidance=guidance)
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(channel.DEMO_USERS)),
        csrf_secret=channel.FIXTURE_CSRF_SECRET,
        trusted_proxy_hosts={"127.0.0.1", "::1", "testserver"},
        allowed_hosts={"127.0.0.1", "::1", "localhost", "testserver", f"127.0.0.1:{port}"},
        channel_services=bundle, product_catalog=composition.product_catalog,
        media_services=composition.media_bundle(), sales_packaging=packaging,
        size_measurements=measurements,
    )
    app = channel.demo_identity_app(app, actor="peter")
    composition.fixture_size_grid_port = port_adapter
    composition.fixture_size_guidance_ai = guidance_ai
    return app, composition


def run_fixture_server(*, host: str = "127.0.0.1", port: int = 8898,
                       create_mode: str = "success", grid_scenario: str = "required") -> None:
    channel.validate_fixture_environment()
    if host not in channel.LOOPBACK_HOSTS:
        raise ValueError("fixture host must be loopback-only")
    app, composition = build_fixture(port=port, create_mode=create_mode, grid_scenario=grid_scenario)
    atexit.register(composition.close)
    print(f"尺码引导合成 fixture 已就绪：数据仅位于 {composition.base_dir}", flush=True)
    print(f"http://{host}:{port}/channel/plans/{SOURCE_PLAN}", flush=True)
    import uvicorn
    uvicorn.run(app, host=host, port=port, log_level="info")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "::1"))
    parser.add_argument("--port", type=int, default=8898)
    parser.add_argument("--create-mode", choices=("success", "unknown"), default="success")
    parser.add_argument("--grid-scenario", choices=("required", "optional", "existing"), default="required",
                        help="尺码表初始场景：必须新建、类目不要求尺码表、或可匹配已有表")
    args = parser.parse_args()
    run_fixture_server(host=args.host, port=args.port, create_mode=args.create_mode,
                       grid_scenario=args.grid_scenario)


if __name__ == "__main__":
    main()
