"""尺码表真实浏览器验收：真实页面/Application/SQLite，合成渠道 Port。

只允许临时数据根；不读取正式图片、商品或凭证，也不访问渠道网络。
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sys
import tempfile

_TEST_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_TEST_ROOT))

from fixtures.channel import browser_fixture as fixture


class SyntheticSizeGridPort:
    def __init__(self):
        self.grids = {}
        self.create_calls = 0

    def size_grid_schema(self, account, category_id, *, template_attributes=None):
        template = {"id": "GENDER", "name": "Género", "value_type": "list",
                    "required": True, "read_only": False, "multivalued": False,
                    "values": [{"id": "fixture-female", "name": "Mujer"}]}
        selected = (template_attributes or {}).get("GENDER") == "fixture-female"
        common = {"required": True, "read_only": False, "multivalued": False,
                  "values": [], "units": [], "supported_measure_types": []}
        fields = [dict(common, id="SIZE", name="Talla", value_type="string"),
                  dict(common, id="WAIST_FROM", name="Contorno de cintura desde",
                       description_zh="人体腰围下限", value_type="number_unit", units=["cm"],
                       supported_measure_types=["BODY_MEASURE"]),
                  dict(common, id="WAIST_TO", name="Contorno de cintura hasta",
                       description_zh="人体腰围上限", value_type="number_unit", units=["cm"],
                       supported_measure_types=["BODY_MEASURE"])]
        return {"category_id": category_id, "domain_id": "MLC-FIXTURE_SHORTS", "site_id": "MLC",
                "enabled": True, "required": True, "supported": True,
                "unsupported_reason": None if selected else "template_selection_required",
                "missing_template_attribute_ids": [] if selected else ["GENDER"],
                "template_attributes": [template], "filter_fields": [],
                "row_fields": fields if selected else [], "validation_errors": [],
                "supported_measure_types": ["BODY_MEASURE"] if selected else []}

    def discover_size_grids(self, account, category_id, *, grid_id=None, template_attributes=None):
        grids = list(self.grids.values())
        if grid_id:
            grids = [g for g in grids if g["grid_id"] == grid_id]
        return {"category_id": category_id, "domain_id": "MLC-FIXTURE_SHORTS",
                "site_id": "MLC", "enabled": True, "required": True, "supported": True,
                "grids": deepcopy(grids), "retrieved_at": "2026-10-06T00:00:00+00:00"}

    def preview_size_grid(self, account, category_id, *, name, template_attributes, rows, measure_type=None):
        errors = []
        built = []
        if template_attributes.get("GENDER") != "fixture-female":
            errors.append({"code": "template_required", "field": "GENDER", "message": "请选择性别。"})
        for i, row in enumerate(rows):
            attrs = [{"id": "SIZE", "values": [{"name": row.get("SIZE", "")}]}]
            if not row.get("SIZE"):
                errors.append({"code": "size_required", "field": f"rows[{i}].SIZE", "message": "请填写尺码。"})
            for field in ("WAIST_FROM", "WAIST_TO"):
                value = row.get(field, {})
                number = value.get("value") if isinstance(value, dict) else None
                if not isinstance(number, (int, float)) or isinstance(number, bool) or number <= 0:
                    errors.append({"code": "number_unit_invalid", "field": f"rows[{i}].{field}", "message": "请填写有效的腰围和 cm 单位。"})
                else:
                    attrs.append({"id": field, "values": [{"name": f"{number} cm", "struct": {"number": number, "unit": "cm"}}]})
            built.append({"attributes": attrs})
        payload = {"names": {"MLC": name}, "domain_id": "FIXTURE_SHORTS", "site_id": "MLC",
                   "type": "SPECIFIC", "measure_type": measure_type,
                   "attributes": [{"id": "GENDER", "values": [{"id": "fixture-female", "name": "Mujer"}]}],
                   "rows": built}
        return {"valid": not errors, "category_id": category_id, "domain_id": "MLC-FIXTURE_SHORTS",
                "site_id": "MLC", "seller_id": "fixture-seller", "name": name, "measure_type": measure_type,
                "payload": payload, "errors": errors, "warnings": []}

    def create_size_grid(self, account, preview):
        self.create_calls += 1
        payload = preview["payload"]
        grid_id = str(9000000 + self.create_calls)
        rows = []
        for i, row in enumerate(payload["rows"], 1):
            attrs = {a["id"]: a["values"] for a in row["attributes"]}
            rows.append({"row_id": f"{grid_id}:{i}", "size": attrs.pop("SIZE")[0]["name"],
                         "filtrable_size": attrs.pop("FILTRABLE_SIZE", []), "measurements": attrs})
        grid = {"grid_id": grid_id, "name": payload["names"]["MLC"], "domain_id": "FIXTURE_SHORTS",
                "site_id": "MLC", "seller_id": "fixture-seller", "type": "SPECIFIC", "measure_type": payload.get("measure_type"),
                "filters": {a["id"]: a["values"] for a in payload["attributes"]}, "rows": rows}
        self.grids[grid_id] = deepcopy(grid)
        if "UNKNOWN" in grid["name"]:
            raise TimeoutError("synthetic timeout after remote creation")
        return deepcopy(grid)

    def rename_size_grid(self, account, grid_id, *, name):
        self.grids[grid_id]["name"] = name
        return deepcopy(self.grids[grid_id])


def build(port):
    from commerce_ops.application.channel.size_grid_management import SizeGridManagement
    from commerce_ops.infrastructure.sqlite.size_grid_management import SQLiteSizeGridManagementStore
    from commerce_ops.web import FixedUserAccessResolver, create_app

    root = tempfile.mkdtemp(prefix="size-grid-browser-", dir="/private/tmp")
    composition = fixture.build_fixture_composition(base_dir=root)
    port_adapter = SyntheticSizeGridPort()
    # A pre-existing remote-only synthetic chart makes management recovery testable.
    port_adapter.create_size_grid(None, port_adapter.preview_size_grid(
        None, fixture.CATEGORY_ML, name="Tabla de ejemplo",
        template_attributes={"GENDER": "fixture-female"},
        rows=[{"SIZE": "S", "WAIST_FROM": {"value": 68, "unit": "cm"},
               "WAIST_TO": {"value": 72, "unit": "cm"}}], measure_type="BODY_MEASURE"))
    class FixtureGridGate:
        def require_write_allowed(self, context, operation):
            composition.gate.require_write_allowed(context, operation)

        def require_write_allowed_in_transaction(self, context, operation, connection):
            self.require_write_allowed(context, operation)

    grid_gate = FixtureGridGate()
    service = SizeGridManagement(port_adapter, SQLiteSizeGridManagementStore(composition.database, grid_gate),
                                 composition.store, grid_gate, related_products=composition.query)
    bundle = replace(composition.channel_bundle(), size_grid_management=service)
    app = create_app(resolve_user_role=FixedUserAccessResolver(dict(fixture.DEMO_USERS)),
                     csrf_secret=fixture.FIXTURE_CSRF_SECRET,
                     trusted_proxy_hosts={"127.0.0.1", "::1"},
                     allowed_hosts={"127.0.0.1", f"127.0.0.1:{port}"},
                     channel_services=bundle, product_catalog=composition.product_catalog,
                     media_services=composition.media_bundle())
    return fixture.demo_identity_app(app, actor="peter"), root


if __name__ == "__main__":
    import uvicorn
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18903)
    args = parser.parse_args()
    app, root = build(args.port)
    print(f"合成数据根：{root}\nhttp://127.0.0.1:{args.port}/channel/size-grids", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
