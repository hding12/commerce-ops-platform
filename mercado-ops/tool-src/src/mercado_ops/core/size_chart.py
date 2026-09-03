from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mercado_ops.meli.category_api import create_size_chart, fetch_category
from mercado_ops.runtime.publish_draft_store import read_draft, write_draft
from mercado_ops.core.category_info import DOMAIN_SIZE_CHART_MAP


class SizeChartError(Exception):
    """Raised when size chart creation fails."""


@dataclass
class SizeChartRequest:
    store_key: str
    category_id: str
    size_label: str
    filtrable_sizes: list[str]
    workspace_dir: str | None = None
    product_key: str | None = None
    # Body measurements
    chest_from: float | None = None
    chest_to: float | None = None
    waist_from: float | None = None
    waist_to: float | None = None
    hip_from: float | None = None
    hip_to: float | None = None


def _build_chart_body(request: SizeChartRequest, domain_id: str) -> dict[str, Any]:
    chart: dict[str, Any] = {
        "names": {"MLC": f"Talla {request.size_label} Size Chart"},
        "domain_id": domain_id,
        "site_id": "MLC",
        "type": "SPECIFIC",
        "main_attribute": {"attributes": [{"site_id": "MLC", "id": "SIZE"}]},
        "attributes": [
            {"id": "GENDER", "values": []},
            {"id": "BRAND", "values": [{"name": "Generica"}]},
        ],
        "rows": [
            {
                "attributes": [
                    {"id": "SIZE", "values": [{"name": request.size_label}]},
                    {
                        "id": "FILTRABLE_SIZE",
                        "values": [{"name": s} for s in request.filtrable_sizes],
                    },
                ]
            }
        ],
    }

    domain_req = DOMAIN_SIZE_CHART_MAP.get(domain_id, {})
    required_measurements = domain_req.get("required", [])
    row_attrs: list[dict[str, Any]] = chart["rows"][0]["attributes"]

    for meas in required_measurements:
        from_val = getattr(request, f"{meas.lower()}_from", None)
        to_val = getattr(request, f"{meas.lower()}_to", None)
        if from_val is not None:
            row_attrs.append({
                "id": f"{meas}_FROM",
                "values": [{"name": f"{from_val:.0f} cm", "struct": {"number": from_val, "unit": "cm"}}],
            })
        if to_val is not None:
            row_attrs.append({
                "id": f"{meas}_TO",
                "values": [{"name": f"{to_val:.0f} cm", "struct": {"number": to_val, "unit": "cm"}}],
            })

    return chart


def run_create_size_chart(request: SizeChartRequest) -> dict[str, Any]:
    ws_dir = Path(request.workspace_dir) if request.workspace_dir else Path.cwd()

    cat_data = fetch_category(request.category_id, ws_dir, request.store_key)
    domain_id = cat_data.get("settings", {}).get("domain_id", "")
    if not domain_id:
        raise SizeChartError(f"Category {request.category_id} has no domain_id")

    if domain_id not in DOMAIN_SIZE_CHART_MAP:
        raise SizeChartError(
            f"Unknown domain {domain_id}. Known domains: {list(DOMAIN_SIZE_CHART_MAP.keys())}"
        )

    chart_body = _build_chart_body(request, domain_id)
    result = create_size_chart(chart_body, ws_dir, request.store_key)

    chart_info = {
        "grid_id": result["id"],
        "rows": {request.size_label: {"row_id": f"{result['id']}:1"}},
    }

    if request.product_key:
        draft_path = ws_dir / "state" / request.store_key / "publish-drafts" / f"{request.product_key}.json"
        if draft_path.exists():
            import json
            draft = json.loads(draft_path.read_text(encoding="utf-8"))
            draft["size_chart"] = chart_info
            draft_path.write_text(
                json.dumps(draft, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

    return chart_info
