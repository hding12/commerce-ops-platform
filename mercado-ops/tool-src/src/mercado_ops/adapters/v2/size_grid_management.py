"""Dynamic Mercado Libre size-grid discovery, validation, creation and rename.

This module is an adapter-side boundary only. It does not persist previews or
provide idempotency; callers own those concerns and must persist UNKNOWN writes.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from . import rules
from ._clean import clean_required_free_text, utc_now
from .contracts import ChannelAccountView, is_mercado_libre
from .errors import AdapterInputError, ChannelError, ChannelFailureKind, UncertainReasonKind, UncertainTransportError
from .client import CredentialFailure
from .transport import HttpFailure, TransportFailure, TransportFailureReason


_MEASURE_TYPES = ("BODY_MEASURE", "CLOTHING_MEASURE")


def _valid_chart_name(name: str) -> bool:
    return 1 <= len(name) <= 60 and all(char.isalnum() or char == " " for char in name)


def _tagged(attribute: Mapping[str, Any], tag: str) -> bool:
    tags = attribute.get("tags")
    return bool(tags.get(tag)) if isinstance(tags, Mapping) else isinstance(tags, list) and tag in tags


def _attributes(node: Any) -> dict[str, Mapping[str, Any]]:
    found: dict[str, Mapping[str, Any]] = {}
    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            if isinstance(value.get("id"), str) and isinstance(value.get("value_type"), str):
                found.setdefault(value["id"], value)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(node)
    return found


def _official_values(raw: Any) -> list[dict[str, str]]:
    result = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, Mapping) and item.get("id") is not None and isinstance(item.get("name"), str):
                result.append({"id": str(item["id"]), "name": item["name"]})
    return result


def _unit_names(field: Mapping[str, Any]) -> list[str]:
    candidates = field.get("units") or field.get("allowed_units")
    result: list[str] = []
    if isinstance(candidates, list):
        for unit in candidates:
            value = (unit.get("id") or unit.get("name")) if isinstance(unit, Mapping) else unit
            if isinstance(value, str) and value and value not in result:
                result.append(value)
    struct = field.get("value_struct")
    if not result and isinstance(struct, Mapping) and isinstance(struct.get("unit"), str):
        result.append(struct["unit"])
    return result


def _field_doc(aid: str, field: Mapping[str, Any]) -> dict[str, Any]:
    measures = [kind for kind in _MEASURE_TYPES if _tagged(field, kind)]
    return {
        "id": aid,
        "name": field.get("name") if isinstance(field.get("name"), str) else aid,
        "value_type": field.get("value_type"),
        "required": _tagged(field, "required"),
        "read_only": _tagged(field, "read_only") or _tagged(field, "fixed"),
        "multivalued": _tagged(field, "multivalued"),
        "allow_custom_value": _tagged(field, "allow_custom_value") or field.get("value_type") == "string",
        "values": _official_values(field.get("values")),
        "units": _unit_names(field),
        "supported_measure_types": measures,
        "min_value": _official_bound(field, ("value_min", "min", "minimum")),
        "max_value": _official_bound(field, ("value_max", "max", "maximum")),
        "description_zh": ("输入该行的尺码标签。" if aid == "SIZE" else "选择官方尺码筛选值。" if aid == "FILTRABLE_SIZE" else "按官方字段类型填写；测量单位和值必须来自官方 schema。"),
    }


def _official_bound(field: Mapping[str, Any], keys: tuple[str, ...]) -> float | None:
    constraints = field.get("value_constraints")
    for source in (field, constraints if isinstance(constraints, Mapping) else {}):
        for key in keys:
            value = source.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
                return float(value)
    return None


class SizeGridManagement:
    """Operations that need a MercadoChannelAdapter's safe error mapping."""

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter
        self._client = adapter._client
        self._site_id = adapter._site_id

    def _account(self, account: ChannelAccountView) -> None:
        self._adapter._require_mercado_account(account)

    def _category(self, category_id: str) -> str:
        category_id = clean_required_free_text(category_id, field="category_id", max_length=64)
        if re.fullmatch(re.escape(self._site_id) + r"[0-9]+", category_id) is None:
            raise ChannelError(ChannelFailureKind.LISTING, "category id must belong to the configured Mercado site", code="category_off_site")
        return category_id

    @staticmethod
    def _public_value(value: Mapping[str, Any]) -> dict[str, Any]:
        return {key: value[key] for key in ("id", "name", "struct") if value.get(key) is not None}

    @staticmethod
    def _chart_owner_id(chart: Mapping[str, Any]) -> str | None:
        owner = chart.get("seller_id")
        if owner in (None, ""):
            owner = chart.get("user_id")
        return str(owner) if owner not in (None, "") else None

    @classmethod
    def _seller_search_proves_owner(cls, charts: Any, grid_id: str, seller_id: str) -> bool:
        if not isinstance(charts, list):
            return False
        match = next((item for item in charts if isinstance(item, Mapping) and str(item.get("id")) == grid_id), None)
        if match is None or match.get("type") == "STANDARD":
            return False
        search_owner = cls._chart_owner_id(match)
        return search_owner is None or search_owner == seller_id

    def _map_error(self, exc: Exception) -> None:
        if isinstance(exc, CredentialFailure):
            raise ChannelError(ChannelFailureKind.AUTHENTICATION, "credential for the account is unavailable", code="credential_unavailable") from exc
        if isinstance(exc, TransportFailure):
            raise self._adapter._uncertain_from_transport(exc) from exc
        if isinstance(exc, HttpFailure):
            raise self._adapter._channel_error_from_http(exc) from exc
        raise exc

    def _schema(self, account: ChannelAccountView, category_id: str, template_attributes: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._account(account)
        category_id = self._category(category_id)
        if template_attributes is None:
            template_attributes = {}
        if not isinstance(template_attributes, Mapping) or any(not isinstance(k, str) or not (isinstance(v, str) or isinstance(v, list) and all(isinstance(item, str) for item in v)) for k, v in template_attributes.items()):
            raise AdapterInputError("template_attributes must map official attribute ids to values", details={"field": "template_attributes", "reason": "invalid_type"})
        try:
            category = self._client.get_category(category_id)
            category_attributes = self._client.get_category_attributes(category_id)
            domain_id = rules.category_domain_id(category)
            active = self._client.get_active_size_chart_domains(credential_ref=account.credential_ref)
            active_domains = active.get("domains", [])
            enabled = isinstance(domain_id, str) and any(isinstance(item, Mapping) and item.get("domain_id") == domain_id for item in active_domains)
            base = self._client.get_domain_technical_specs(
                domain_id, credential_ref=account.credential_ref
            ) if domain_id else {}
            domain_fields = _attributes(base.get("input", base))
            templates = {aid: field for aid, field in domain_fields.items() if _tagged(field, "grid_template_required")}
            cat_by_id = {item.get("id"): item for item in category_attributes if isinstance(item, Mapping) and isinstance(item.get("id"), str)}
            template_docs = []
            template_inputs = []
            errors = []
            for aid, field in sorted(templates.items()):
                source = cat_by_id.get(aid) or field
                values = _official_values(source.get("values"))
                template_docs.append({"id": aid, "name": source.get("name") or field.get("name") or aid, "value_type": field.get("value_type"), "required": True, "read_only": _tagged(field, "read_only"), "multivalued": _tagged(field, "multivalued"), "values": values})
                template_docs[-1]["description_zh"] = "选择官方模板条件；系统不会替你推断。"
                if _tagged(field, "read_only") or _tagged(field, "fixed"):
                    errors.append({"code": "template_attribute_read_only", "field": aid, "message": "Official template field is read-only."})
                    continue
                chosen = template_attributes.get(aid)
                if chosen is None:
                    errors.append({"code": "template_required", "field": aid, "message": "Choose a value from the official template options."})
                    continue
                match = next((item for item in values if isinstance(chosen, str) and chosen.casefold() in (item["id"].casefold(), item["name"].casefold())), None)
                if not match:
                    errors.append({"code": "template_value_invalid", "field": aid, "message": "Value is not in the official options."})
                    continue
                template_inputs.append({"id": aid, "name": source.get("name") or field.get("name") or aid, "value_id": match["id"], "value_name": match["name"], "value_struct": None, "values": [{**match, "struct": None}], "attribute_group_id": source.get("attribute_group_id", "OTHERS"), "attribute_group_name": source.get("attribute_group_name", "Otros")})
            missing_templates = [item["id"] for item in template_docs if item["id"] not in template_attributes]
            reason = None if domain_id and enabled else ("size_grid_domain_missing" if not domain_id else "size_grid_domain_disabled")
            if reason is None and missing_templates:
                reason = "template_selection_required"
            static_required_ids = sorted(rules.required_attribute_ids(category_attributes))
            base_result: dict[str, Any] = {"category_id": category_id, "domain_id": domain_id, "site_id": self._site_id, "enabled": bool(enabled), "required": bool(domain_id and (category_id in rules.SIZE_CHART_REQUIRED_CATEGORIES or domain_id in rules.SIZE_CHART_DOMAINS or "SIZE_GRID_ID" in static_required_ids)), "supported": bool(domain_id and enabled), "unsupported_reason": reason, "missing_template_attribute_ids": missing_templates, "validation_errors": errors, "template_attributes": template_docs, "filter_fields": [], "row_fields": [], "main_attribute_candidates": [], "supported_measure_types": [], "_template_inputs": template_inputs, "_static_required_attribute_ids": static_required_ids, "_errors": errors}
            if not domain_id or not enabled or errors or (templates and not template_attributes):
                if templates and not template_attributes:
                    base_result["unsupported_reason"] = "template_selection_required"
                return base_result
            grid_spec = self._client.get_size_grid_technical_specs(domain_id, template_inputs, credential_ref=account.credential_ref)
            fields = _attributes(grid_spec.get("input", grid_spec))
            filter_fields, row_fields = [], []
            measure_types: set[str] = set()
            main_candidates = []
            for aid, field in sorted(fields.items()):
                doc = _field_doc(aid, field)
                if aid in cat_by_id and not doc["values"]:
                    doc["values"] = _official_values(cat_by_id[aid].get("values"))
                # Mercado documents FILTRABLE_SIZE as read_only even though custom
                # size charts require the seller to choose one of its official list
                # values per row. This exception is scoped to that exact schema shape.
                if aid == "FILTRABLE_SIZE":
                    doc["read_only"] = not (
                        doc["value_type"] == "list" and bool(doc["values"])
                    )
                if _tagged(field, "main_attribute_candidate"):
                    main_candidates.append({"id": aid, "name": field.get("name") or aid, "value_type": field.get("value_type"), "read_only": doc["read_only"], "description_zh": "官方允许作为主尺码属性的候选字段。"})
                if _tagged(field, "grid_filter"):
                    filter_fields.append(doc)
                if (not _tagged(field, "grid_filter") and not doc["read_only"]) or aid in {"SIZE", "FILTRABLE_SIZE"}:
                    row_fields.append(doc)
                    measure_types.update(doc["supported_measure_types"])
            filters_by_id = {item["id"]: item for item in filter_fields}
            for aid, chosen in template_attributes.items():
                if aid in templates:
                    continue
                field = fields.get(aid)
                if field is None or not _tagged(field, "grid_filter"):
                    errors.append({"code": "template_attribute_unknown", "field": aid, "message": "Attribute is not an official template or grid filter."})
                    continue
                if _tagged(field, "read_only") or _tagged(field, "fixed"):
                    errors.append({"code": "template_attribute_read_only", "field": aid, "message": "Field is read-only in the official schema."})
                    continue
                values = _official_values(field.get("values"))
                requested = chosen if isinstance(chosen, list) else [chosen]
                resolved = [next((v for v in values if isinstance(value, str) and value.casefold() in (v["id"].casefold(), v["name"].casefold())), None) for value in requested]
                custom_allowed = field.get("value_type") == "string" or _tagged(field, "allow_custom_value")
                if custom_allowed and len(requested) == 1 and isinstance(requested[0], str) and requested[0].strip():
                    filters_by_id[aid] = _field_doc(aid, field)
                    continue
                if not requested or any(value is None for value in resolved):
                    errors.append({"code": "filter_value_invalid", "field": aid, "message": "Choose value IDs from the official schema."})
                    continue
                if len(resolved) > 1 and not _tagged(field, "multivalued"):
                    errors.append({"code": "filter_multivalue_unsupported", "field": aid, "message": "Official schema does not permit multiple values."})
                    continue
                filters_by_id[aid] = _field_doc(aid, field)
            filter_fields = [filters_by_id[key] for key in sorted(filters_by_id)]
            base_result.update({"filter_fields": filter_fields, "row_fields": row_fields, "main_attribute_candidates": main_candidates, "supported_measure_types": sorted(measure_types)})
            if not any(item["id"] == "SIZE" and not item["read_only"] for item in main_candidates):
                base_result["supported"] = False
                base_result["unsupported_reason"] = "main_attribute_schema_unsupported" if main_candidates else "main_attribute_candidate_missing"
            base_result["_grid_fields"] = fields
            template_ids = {item["id"] for item in template_docs}
            base_result["_filter_values"] = {
                aid: value for aid, value in template_attributes.items()
                if aid in filters_by_id and aid not in template_ids
            }
            return base_result
        except CredentialFailure as exc:
            raise ChannelError(ChannelFailureKind.AUTHENTICATION, "credential for the account is unavailable", code="credential_unavailable") from exc
        except (TransportFailure, HttpFailure) as exc:
            self._map_error(exc)

    def schema(self, account: ChannelAccountView, category_id: str, *, template_attributes: Mapping[str, Any] | None = None) -> dict[str, Any]:
        result = self._schema(account, category_id, template_attributes)
        return {key: value for key, value in result.items() if not key.startswith("_")}

    def discover(self, account: ChannelAccountView, category_id: str, *, grid_id: str | None = None, template_attributes: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._account(account)
        category_id = self._category(category_id)
        if grid_id is not None:
            if re.fullmatch(r"[0-9]+", grid_id) is None:
                raise ChannelError(ChannelFailureKind.LISTING, "size grid id is invalid", code="size_grid_invalid")
            try:
                category = self._client.get_category(category_id)
                category_attributes = self._client.get_category_attributes(category_id)
                domain_id = rules.category_domain_id(category)
                if not domain_id:
                    raise ChannelError(ChannelFailureKind.LISTING, "category has no official size grid domain", code="size_grid_domain_missing")
                user = self._client.get_current_user(credential_ref=account.credential_ref)
                seller_id = str(user.get("id")) if user.get("id") not in (None, "") else None
                chart = self._client.get_size_chart(grid_id, credential_ref=account.credential_ref)
                if str(chart.get("id")) != grid_id or chart.get("site_id") != self._site_id or str(chart.get("domain_id", "")).removeprefix(self._site_id + "-") != domain_id.removeprefix(self._site_id + "-"):
                    raise ChannelError(ChannelFailureKind.LISTING, "size grid does not match the category domain and site", code="size_grid_context_mismatch")
                owner = self._chart_owner_id(chart)
                is_standard = chart.get("type") == "STANDARD"
                if not is_standard and seller_id is None:
                    raise ChannelError(ChannelFailureKind.LISTING, "size grid ownership could not be verified", code="size_grid_owner_unverified")
                if not is_standard and owner is not None and owner != seller_id:
                    raise ChannelError(ChannelFailureKind.LISTING, "size grid does not belong to this account", code="size_grid_owner_mismatch")
                if not is_standard and owner is None:
                    attrs = chart.get("attributes") if isinstance(chart.get("attributes"), list) else []
                    found = self._client.search_size_charts_all(domain_id=domain_id.removeprefix(self._site_id + "-"), seller_id=user.get("id"), attributes=attrs, credential_ref=account.credential_ref).get("charts", [])
                    if seller_id is None or not self._seller_search_proves_owner(found, grid_id, seller_id):
                        raise ChannelError(ChannelFailureKind.LISTING, "size grid ownership could not be verified", code="size_grid_owner_unverified")
                active = self._client.get_active_size_chart_domains(credential_ref=account.credential_ref)
                active_domains = active.get("domains", [])
                enabled = any(isinstance(item, Mapping) and item.get("domain_id") == domain_id for item in active_domains)
                grid = self._grid_from_doc(chart, grid_id, domain_id, verified_seller_id=None if is_standard else seller_id)
                return {"category_id": category_id, "domain_id": domain_id, "enabled": bool(enabled), "required": bool(category_id in rules.SIZE_CHART_REQUIRED_CATEGORIES or domain_id in rules.SIZE_CHART_DOMAINS or "SIZE_GRID_ID" in rules.required_attribute_ids(category_attributes)), "supported": bool(enabled), "unsupported_reason": None if enabled else "size_grid_domain_disabled", "missing_template_attribute_ids": [], "static_required_attribute_ids": sorted(rules.required_attribute_ids(category_attributes)), "grids": [grid], "retrieved_at": utc_now().isoformat()}
            except (CredentialFailure, TransportFailure, HttpFailure) as exc:
                self._map_error(exc)
        schema = self._schema(account, category_id, template_attributes)
        if not schema["supported"]:
            return {key: schema.get(key) for key in ("category_id", "domain_id", "site_id", "enabled", "required", "supported", "unsupported_reason", "missing_template_attribute_ids")} | {"static_required_attribute_ids": [], "grids": [], "retrieved_at": utc_now().isoformat()}
        non_guidance_errors = [item for item in schema.get("_errors", []) if item.get("code") != "template_required"]
        if non_guidance_errors:
            return {key: schema.get(key) for key in ("category_id", "domain_id", "site_id", "enabled", "required", "supported", "unsupported_reason", "missing_template_attribute_ids", "validation_errors")} | {"static_required_attribute_ids": [], "grids": [], "retrieved_at": utc_now().isoformat()}
        attrs = []
        for item in schema.get("_template_inputs", []):
            if isinstance(item, Mapping):
                attrs.append({"id": item["id"], "values": item["values"]})
        for aid, requested in schema.get("_filter_values", {}).items():
            field = schema.get("_grid_fields", {}).get(aid, {})
            requested_values = requested if isinstance(requested, list) else [requested]
            if (field.get("value_type") == "string" or _tagged(field, "allow_custom_value")) and len(requested_values) == 1 and isinstance(requested_values[0], str):
                attrs.append({"id": aid, "values": [{"name": requested_values[0]}]})
                continue
            resolved = [next((v for v in _official_values(field.get("values")) if isinstance(value, str) and value.casefold() in (v["id"].casefold(), v["name"].casefold())), None) for value in requested_values]
            if all(resolved): attrs.append({"id": aid, "values": resolved})
        try:
            user = self._client.get_current_user(credential_ref=account.credential_ref)
            seller_id = str(user.get("id")) if user.get("id") not in (None, "") else None
            if seller_id is None:
                raise ChannelError(ChannelFailureKind.LISTING, "size grid ownership could not be verified", code="size_grid_owner_unverified")
            if grid_id:
                if re.fullmatch(r"[0-9]+", grid_id) is None:
                    raise ChannelError(ChannelFailureKind.LISTING, "size grid id is invalid", code="size_grid_invalid")
                charts_doc = {"charts": [self._client.get_size_chart(grid_id, credential_ref=account.credential_ref)]}
            else:
                domain = schema["domain_id"].split("-", 1)[-1]
                charts_doc = self._client.search_size_charts_all(domain_id=domain, seller_id=user.get("id"), attributes=attrs, credential_ref=account.credential_ref)
        except (CredentialFailure, TransportFailure, HttpFailure) as exc:
            self._map_error(exc)
        charts = charts_doc.get("charts")
        if not isinstance(charts, list):
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "channel response could not be parsed; outcome unknown", method="POST", endpoint="catalog/charts/search")
        grids = []
        for raw in charts:
            if not isinstance(raw, Mapping) or raw.get("id") is None:
                continue
            raw_id = str(raw["id"])
            raw_domain = raw.get("domain_id")
            expected = schema["domain_id"].removeprefix(self._site_id + "-")
            if raw.get("site_id") != self._site_id or not isinstance(raw_domain, str) or raw_domain.removeprefix(self._site_id + "-") != expected:
                raise ChannelError(ChannelFailureKind.LISTING, "size grid does not match the category domain and site", code="size_grid_context_mismatch")
            if not isinstance(raw.get("rows"), list) or not isinstance(raw.get("attributes"), list):
                try:
                    raw = self._client.get_size_chart(raw_id, credential_ref=account.credential_ref)
                except (CredentialFailure, TransportFailure, HttpFailure) as exc:
                    self._map_error(exc)
            raw_owner = self._chart_owner_id(raw)
            is_standard = raw.get("type") == "STANDARD"
            if not is_standard and raw_owner is not None and raw_owner != seller_id:
                raise ChannelError(ChannelFailureKind.LISTING, "size grid does not belong to this account", code="size_grid_owner_mismatch")
            if str(raw.get("id")) != raw_id or raw.get("site_id") != self._site_id or not isinstance(raw.get("domain_id"), str) or raw.get("domain_id").removeprefix(self._site_id + "-") != expected:
                raise ChannelError(ChannelFailureKind.LISTING, "size grid does not match the category domain and site", code="size_grid_context_mismatch")
            name_doc = raw.get("names") or raw.get("name")
            name = name_doc.get(self._site_id) if isinstance(name_doc, Mapping) else name_doc
            chart_filters: dict[str, list[dict[str, Any]]] = {}
            for attr in raw.get("attributes", []) if isinstance(raw.get("attributes"), list) else []:
                if not isinstance(attr, Mapping) or not isinstance(attr.get("id"), str): continue
                vals = attr.get("values")
                if isinstance(vals, list): chart_filters[attr["id"]] = [self._public_value(v) for v in vals if isinstance(v, Mapping)]
            row_docs = []
            for row in raw.get("rows", []) if isinstance(raw.get("rows"), list) else []:
                if not isinstance(row, Mapping) or row.get("id") is None:
                    continue
                size, filtrable, measurements = None, [], {}
                for attr in row.get("attributes", []) if isinstance(row.get("attributes"), list) else []:
                    if not isinstance(attr, Mapping) or not isinstance(attr.get("id"), str):
                        continue
                    vals = attr.get("values")
                    normalized_values = [self._public_value(v) for v in vals if isinstance(v, Mapping)] if isinstance(vals, list) else []
                    val = vals[0] if isinstance(vals, list) and vals and isinstance(vals[0], Mapping) else None
                    if not isinstance(val, Mapping):
                        continue
                    text = val.get("name")
                    struct = val.get("struct")
                    if isinstance(struct, Mapping) and struct.get("number") is not None:
                        text = f"{struct['number']} {struct.get('unit', '')}".strip()
                    if isinstance(text, str):
                        if attr["id"] == "SIZE": size = text
                        elif attr["id"] == "FILTRABLE_SIZE": filtrable = normalized_values
                        else: measurements[attr["id"]] = normalized_values
                if size:
                    row_id = str(row["id"])
                    if row_id.isdigit(): row_id = f"{raw_id}:{row_id}"
                    row_docs.append({"row_id": row_id, "size": size, "filtrable_size": filtrable, "measurements": measurements})
            if not isinstance(name, str) or not name.strip(): name = f"Size grid {raw_id}"
            grids.append({"grid_id": raw_id, "name": name.strip(), "domain_id": expected, "site_id": self._site_id, "seller_id": raw_owner if is_standard else raw_owner or seller_id, "type": raw.get("type") if isinstance(raw.get("type"), str) else None, "measure_type": raw.get("measure_type") if isinstance(raw.get("measure_type"), str) else None, "filters": chart_filters, "rows": row_docs})
        return {"category_id": category_id, "domain_id": schema["domain_id"], "enabled": schema["enabled"], "required": schema["required"], "supported": True, "unsupported_reason": schema.get("unsupported_reason"), "missing_template_attribute_ids": schema.get("missing_template_attribute_ids", []), "validation_errors": schema.get("validation_errors", []), "static_required_attribute_ids": schema.get("_static_required_attribute_ids", []), "grids": grids, "retrieved_at": utc_now().isoformat()}

    def preview(self, account: ChannelAccountView, category_id: str, *, name: str, template_attributes: Mapping[str, str], rows: Sequence[Mapping[str, Any]], measure_type: str | None = None) -> dict[str, Any]:
        schema = self._schema(account, category_id, template_attributes)
        errors = list(schema.get("_errors", []))
        try:
            name = clean_required_free_text(name, field="name", max_length=60)
            if not _valid_chart_name(name): raise ValueError("invalid chart name")
        except Exception: errors.append({"code": "name_invalid", "field": "name", "message": "Name must contain 1 to 60 characters."}); name = ""
        if not schema["supported"]: errors.append({"code": schema["unsupported_reason"] or "size_grid_unsupported", "field": "category_id", "message": "This category does not expose a supported official size grid schema."})
        fields = schema.get("_grid_fields", {})
        row_fields = {item["id"]: item for item in schema.get("row_fields", [])}
        template_ids = {item["id"] for item in schema.get("template_attributes", [])}
        selected_filters = schema.get("_filter_values", {})
        for field in schema.get("filter_fields", []):
            if field["required"] and field["id"] not in template_ids and field["id"] not in selected_filters and field["id"] != "FILTRABLE_SIZE":
                errors.append({"code": "grid_filter_required", "field": field["id"], "message": "Choose an official filter value."})
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)) or not rows:
            errors.append({"code": "rows_required", "field": "rows", "message": "Provide at least one size row."}); rows = []
        if measure_type is not None and measure_type not in _MEASURE_TYPES:
            errors.append({"code": "measure_type_invalid", "field": "measure_type", "message": "Measure type must be an official supported type."})
        found_types = set(schema.get("supported_measure_types", []))
        if measure_type and measure_type not in found_types:
            errors.append({"code": "measure_type_unsupported", "field": "measure_type", "message": "Measure type is not present in the official schema."})
        selected_type = measure_type or (next(iter(found_types)) if len(found_types) == 1 else None)
        size_ids = {aid for aid in row_fields if aid == "SIZE"}
        if not size_ids:
            errors.append({"code": "size_field_missing", "field": "rows", "message": "Official schema does not expose SIZE."})
        built_rows = []
        seen_sizes = set()
        for index, raw_row in enumerate(rows, 1):
            if not isinstance(raw_row, Mapping):
                errors.append({"code": "row_invalid", "field": f"rows[{index-1}]", "message": "Each row must be an object."}); continue
            unknown = set(raw_row) - set(row_fields)
            for aid in sorted(unknown): errors.append({"code": "row_field_unknown", "field": f"rows[{index-1}].{aid}", "message": "Field is not writable in the official schema."})
            normalized = []
            size = raw_row.get("SIZE")
            if not isinstance(size, str) or not size.strip():
                errors.append({"code": "size_required", "field": f"rows[{index-1}].SIZE", "message": "Size label is required."})
            else:
                key = size.strip().casefold()
                if key in seen_sizes: errors.append({"code": "size_duplicate", "field": f"rows[{index-1}].SIZE", "message": "Size labels must be unique."})
                seen_sizes.add(key)
            for aid, field in row_fields.items():
                if field["supported_measure_types"] and selected_type not in field["supported_measure_types"]:
                    if aid in raw_row:
                        errors.append({"code": "measure_field_mismatch", "field": f"rows[{index-1}].{aid}", "message": "Field belongs to a different measure type."})
                    continue
                if field["read_only"]:
                    if aid in raw_row:
                        errors.append({"code": "row_field_read_only", "field": f"rows[{index-1}].{aid}", "message": "Field is read-only in the official schema."})
                    elif aid == "FILTRABLE_SIZE" and field["required"]:
                        errors.append({"code": "row_field_required", "field": f"rows[{index-1}].{aid}", "message": "Required official field is missing."})
                    continue
                if aid not in raw_row:
                    if field["required"]: errors.append({"code": "row_field_required", "field": f"rows[{index-1}].{aid}", "message": "Required official field is missing."})
                    continue
                value = raw_row[aid]
                value_type = field["value_type"]
                if value_type == "list":
                    requested_values = value if isinstance(value, list) else [value]
                    if not requested_values or (len(requested_values) > 1 and not _tagged(fields.get(aid, {}), "multivalued")):
                        errors.append({"code": "enum_invalid", "field": f"rows[{index-1}].{aid}", "message": "Choose official enum values allowed by the schema."}); continue
                    if aid == "FILTRABLE_SIZE":
                        resolved = [next((v for v in field["values"] if isinstance(choice, str) and choice.casefold() == v["id"].casefold()), None) for choice in requested_values]
                    else:
                        resolved = [next((v for v in field["values"] if isinstance(choice, str) and choice.casefold() in (v["id"].casefold(), v["name"].casefold())), None) for choice in requested_values]
                    if any(item is None for item in resolved): errors.append({"code": "enum_invalid", "field": f"rows[{index-1}].{aid}", "message": "Value is not in the official enum."}); continue
                    ids = [item["id"] for item in resolved]
                    if len(set(ids)) != len(ids): errors.append({"code": "enum_duplicate", "field": f"rows[{index-1}].{aid}", "message": "Official enum values must be unique."}); continue
                    normalized.append({"id": aid, "values": [{"id": item["id"], "name": item["name"], "struct": None} for item in resolved]})
                elif value_type == "number_unit":
                    if not field["units"]:
                        errors.append({"code": "unit_schema_missing", "field": f"rows[{index-1}].{aid}", "message": "Official schema did not provide a supported unit."}); continue
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and len(field["units"]) == 1:
                        value = {"value": value, "unit": field["units"][0]}
                    if not isinstance(value, Mapping) or isinstance(value.get("value", value.get("number")), bool) or not isinstance(value.get("value", value.get("number")), (int, float)) or not math.isfinite(float(value.get("value", value.get("number")))) or not isinstance(value.get("unit"), str):
                        errors.append({"code": "number_unit_invalid", "field": f"rows[{index-1}].{aid}", "message": "Provide an explicit finite number and unit."}); continue
                    if field["units"] and value["unit"] not in field["units"]:
                        errors.append({"code": "unit_invalid", "field": f"rows[{index-1}].{aid}", "message": "Unit is not in the official schema."}); continue
                    number_value = value.get("value", value.get("number"))
                    if (field["min_value"] is not None and float(number_value) < field["min_value"]) or (field["max_value"] is not None and float(number_value) > field["max_value"]):
                        errors.append({"code": "number_out_of_range", "field": f"rows[{index-1}].{aid}", "message": "Measurement is outside the official range."}); continue
                    if float(number_value) <= 0:
                        errors.append({"code": "number_invalid", "field": f"rows[{index-1}].{aid}", "message": "Measurement must be greater than zero."}); continue
                    amount = int(number_value) if float(number_value).is_integer() else float(number_value)
                    normalized.append({"id": aid, "values": [{"name": f"{amount} {value['unit']}", "struct": {"number": amount, "unit": value["unit"]}}]})
                elif value_type in ("string", "number"):
                    if value_type == "string" and isinstance(value, str) and value.strip(): normalized.append({"id": aid, "values": [{"name": value.strip()}]})
                    elif value_type == "number" and not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value)): normalized.append({"id": aid, "values": [{"name": str(value)}]})
                    else: errors.append({"code": "field_value_invalid", "field": f"rows[{index-1}].{aid}", "message": "Value does not match the official field type."})
                else:
                    errors.append({"code": "field_type_unsupported", "field": f"rows[{index-1}].{aid}", "message": "Official field type is not supported for writes."})
            for upper_id, upper in raw_row.items():
                lower_id = upper_id[:-3] + "_FROM" if isinstance(upper_id, str) and upper_id.endswith("_TO") else None
                if lower_id is None:
                    continue
                if lower_id not in raw_row:
                    errors.append({"code": "range_lower_required", "field": f"rows[{index-1}].{upper_id}", "message": "Range upper value requires its lower value."})
                    continue
                lower = raw_row[lower_id]
                if isinstance(lower, Mapping): lower = lower.get("value", lower.get("number"))
                if isinstance(upper, Mapping): upper = upper.get("value", upper.get("number"))
                lower_unit = raw_row[lower_id].get("unit") if isinstance(raw_row[lower_id], Mapping) else None
                upper_unit = raw_row[upper_id].get("unit") if isinstance(raw_row[upper_id], Mapping) else None
                if lower_unit is not None and upper_unit is not None and lower_unit != upper_unit:
                    errors.append({"code": "range_unit_mismatch", "field": f"rows[{index-1}].{upper_id}", "message": "Range endpoints must use the same official unit."})
                    continue
                if isinstance(lower, (int, float)) and not isinstance(lower, bool) and isinstance(upper, (int, float)) and not isinstance(upper, bool) and math.isfinite(float(lower)) and math.isfinite(float(upper)) and float(upper) < float(lower):
                    errors.append({"code": "range_invalid", "field": f"rows[{index-1}].{upper_id}", "message": "Range upper value must not be smaller than its lower value."})
            built_rows.append({"attributes": normalized})
        if selected_type is None and len(found_types) > 1:
            errors.append({"code": "measure_type_required", "field": "measure_type", "message": "Choose a measure type offered by the official schema."})
        filters = []
        for aid, raw_value in schema.get("_filter_values", {}).items():
            field = fields.get(aid, {})
            selected = raw_value if isinstance(raw_value, list) else [raw_value]
            if (field.get("value_type") == "string" or _tagged(field, "allow_custom_value")) and len(selected) == 1 and isinstance(selected[0], str):
                filters.append({"id": aid, "values": [{"name": selected[0]}]})
                continue
            values = [next((v for v in _official_values(field.get("values")) if isinstance(choice, str) and choice.casefold() in (v["id"].casefold(), v["name"].casefold())), None) for choice in selected]
            if values and all(values): filters.append({"id": aid, "values": values})
        payload = {"names": {self._site_id: name}, "domain_id": schema.get("domain_id", "").removeprefix(self._site_id + "-"), "site_id": self._site_id, "type": "SPECIFIC", "main_attribute": {"attributes": [{"site_id": self._site_id, "id": "SIZE"}]}, "attributes": schema.get("_template_inputs", []) + filters, "rows": built_rows}
        if selected_type: payload["measure_type"] = selected_type
        # Reject duplicate names within the exact official domain/filter context.
        preview_seller_id: str | None = None
        if not errors:
            try:
                user = self._client.get_current_user(credential_ref=account.credential_ref)
                if user.get("id") is not None:
                    preview_seller_id = str(user["id"])
                charts = self._client.search_size_charts_all(domain_id=payload["domain_id"], seller_id=user.get("id"), attributes=payload["attributes"], credential_ref=account.credential_ref).get("charts", [])
                for item in charts if isinstance(charts, list) else []:
                    if not isinstance(item, Mapping) or item.get("id") is None: continue
                    names = item.get("names")
                    existing = names.get(self._site_id) if isinstance(names, Mapping) else None
                    if existing is None:
                        detail = self._client.get_size_chart(str(item["id"]), credential_ref=account.credential_ref)
                        detail_names = detail.get("names")
                        if not isinstance(detail_names, Mapping):
                            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "channel response could not be parsed; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
                        existing = detail_names.get(self._site_id)
                    if isinstance(existing, str) and existing.casefold() == name.casefold():
                        errors.append({"code": "duplicate_name", "field": "name", "message": "A size grid with this name already exists in the selected context."})
                        break
            except (CredentialFailure, TransportFailure, HttpFailure) as exc:
                self._map_error(exc)
        return {"valid": not errors, "category_id": schema["category_id"], "domain_id": schema["domain_id"], "site_id": self._site_id, "seller_id": preview_seller_id, "name": name, "measure_type": selected_type, "payload": payload, "errors": errors, "warnings": []}

    def create(self, account: ChannelAccountView, preview: Mapping[str, Any]) -> dict[str, Any]:
        self._account(account)
        if not isinstance(preview, Mapping) or preview.get("valid") is not True or not isinstance(preview.get("payload"), Mapping):
            raise AdapterInputError("a valid persisted size grid preview is required", details={"field": "preview", "reason": "invalid_preview"})
        payload = dict(preview["payload"])
        seller_id = str(preview.get("seller_id")) if preview.get("seller_id") not in (None, "") else None
        if payload.get("site_id") != self._site_id or not isinstance(payload.get("rows"), list) or not payload["rows"] or not isinstance(payload.get("names"), Mapping) or self._site_id not in payload["names"]:
            raise AdapterInputError("persisted size grid preview has an invalid payload", details={"field": "preview", "reason": "invalid_payload"})
        if seller_id is None:
            raise AdapterInputError("persisted size grid preview has no verified seller", details={"field": "preview", "reason": "seller_required"})
        try:
            result = self._client.create_size_chart(payload, credential_ref=account.credential_ref)
        except TransportFailure as exc:
            self._map_error(exc)
        except HttpFailure as exc:
            if exc.status >= 500:
                raise UncertainTransportError(UncertainReasonKind.RESPONSE_LOST, "channel request failed; outcome unknown", method="POST", endpoint="catalog/charts") from exc
            self._map_error(exc)
        grid_id = result.get("id")
        if grid_id is None or re.fullmatch(r"[0-9]+", str(grid_id)) is None:
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "channel response could not be parsed; outcome unknown", method="POST", endpoint="catalog/charts")
        try:
            chart = self._client.get_size_chart(str(grid_id), credential_ref=account.credential_ref)
        except (CredentialFailure, TransportFailure, HttpFailure) as exc:
            raise self._uncertain_after_write(exc, method="GET") from exc
        expected_name = payload["names"].get(self._site_id)
        expected_measure_type = payload.get("measure_type")
        actual_owner = self._chart_owner_id(chart)
        names_doc = chart.get("names")
        actual_name = names_doc.get(self._site_id) if isinstance(names_doc, Mapping) else None
        actual_domain = chart.get("domain_id")
        expected_domain = str(preview.get("domain_id", "")).removeprefix(self._site_id + "-")
        if (str(chart.get("id")) != str(grid_id) or chart.get("site_id") != self._site_id or chart.get("type") != "SPECIFIC"
                or not isinstance(actual_domain, str) or actual_domain.removeprefix(self._site_id + "-") != expected_domain
                or actual_name != expected_name or chart.get("measure_type") != expected_measure_type
                or (actual_owner is not None and actual_owner != seller_id)):
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
        if actual_owner is None:
            try:
                domain = str(payload.get("domain_id", ""))
                charts = self._client.search_size_charts_all(domain_id=domain.removeprefix(self._site_id + "-"), seller_id=seller_id, attributes=payload.get("attributes", []), credential_ref=account.credential_ref).get("charts", [])
            except (CredentialFailure, TransportFailure, HttpFailure) as exc:
                raise self._uncertain_after_write(exc, method="POST") from exc
            if not self._seller_search_proves_owner(charts, str(grid_id), seller_id):
                raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/search")
        discovered = self._grid_from_doc(chart, str(grid_id), preview.get("domain_id"), verified_seller_id=seller_id)
        self._verify_created_rows(payload.get("rows", []), discovered.get("rows", []))
        self._verify_created_filters(payload.get("attributes", []), discovered.get("filters", {}))
        return discovered

    @staticmethod
    def _uncertain_after_write(exc: Exception, *, method: str) -> UncertainTransportError:
        if isinstance(exc, TransportFailure):
            reason_map = {
                TransportFailureReason.TIMEOUT: UncertainReasonKind.TIMEOUT,
                TransportFailureReason.DISCONNECT: UncertainReasonKind.DISCONNECT,
                TransportFailureReason.RESPONSE_LOST: UncertainReasonKind.RESPONSE_LOST,
                TransportFailureReason.MALFORMED_RESPONSE: UncertainReasonKind.MALFORMED_RESPONSE,
            }
            reason = reason_map.get(exc.reason, UncertainReasonKind.MALFORMED_RESPONSE)
        else:
            reason = UncertainReasonKind.MALFORMED_RESPONSE
        return UncertainTransportError(reason, "channel response could not be parsed; outcome unknown", method=method, endpoint="catalog/charts/{id}")

    @staticmethod
    def _value_signature(value: Mapping[str, Any]) -> tuple[Any, ...] | None:
        if value.get("id") is not None:
            return ("id", str(value["id"]))
        struct = value.get("struct")
        if isinstance(struct, Mapping) and struct.get("number") is not None and isinstance(struct.get("unit"), str):
            return ("struct", float(struct["number"]), struct["unit"])
        if isinstance(value.get("name"), str):
            return ("name", value["name"].casefold())
        return None

    def _verify_created_rows(self, expected_rows: list[Any], actual_rows: list[Any]) -> None:
        def size_key(row: Any) -> str | None:
            if not isinstance(row, Mapping): return None
            if isinstance(row.get("size"), str): return row["size"].casefold()
            for attribute in row.get("attributes", []) if isinstance(row.get("attributes"), list) else []:
                if not isinstance(attribute, Mapping) or attribute.get("id") != "SIZE": continue
                for value in attribute.get("values", []) if isinstance(attribute.get("values"), list) else []:
                    if isinstance(value, Mapping) and isinstance(value.get("name"), str): return value["name"].casefold()
            return None
        expected_by_size = {size_key(row): row for row in expected_rows if size_key(row) is not None}
        actual_by_size = {size_key(row): row for row in actual_rows if size_key(row) is not None}
        if len(expected_by_size) != len(expected_rows) or len(actual_by_size) != len(actual_rows) or set(expected_by_size) != set(actual_by_size):
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
        for size, expected_row in expected_by_size.items():
            actual_row = actual_by_size[size]
            expected_attrs = {item.get("id"): item.get("values", []) for item in expected_row.get("attributes", []) if isinstance(item, Mapping)}
            actual_attrs: dict[str, list[Mapping[str, Any]]] = {
                "SIZE": [{"name": actual_row["size"]}],
                "FILTRABLE_SIZE": actual_row.get("filtrable_size", []),
                **actual_row.get("measurements", {}),
            }
            for attribute_id, values in expected_attrs.items():
                actual_values = actual_attrs.get(attribute_id)
                if not isinstance(values, list) or not isinstance(actual_values, list):
                    raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
                expected_sigs = sorted(filter(None, (self._value_signature(v) for v in values if isinstance(v, Mapping))))
                actual_sigs = sorted(filter(None, (self._value_signature(v) for v in actual_values if isinstance(v, Mapping))))
                if expected_sigs != actual_sigs:
                    raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")

    def _verify_created_filters(self, expected: list[Any], actual: Mapping[str, Any]) -> None:
        if not isinstance(expected, list):
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
        for attribute in expected:
            if not isinstance(attribute, Mapping) or not isinstance(attribute.get("id"), str):
                raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
            expected_values = attribute.get("values")
            if not isinstance(expected_values, list):
                raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
            actual_values = actual.get(attribute["id"])
            if not isinstance(actual_values, list):
                raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
            def signature(value: Mapping[str, Any]) -> tuple[Any, ...] | None:
                # Template inputs can carry the selected official ID outside
                # the nested values element; normalize both official shapes.
                if value.get("id") is None and value.get("value_id") is not None:
                    value = {"id": value["value_id"], "name": value.get("value_name")}
                return self._value_signature(value)
            expected_sigs = sorted(filter(None, (signature(value) for value in expected_values if isinstance(value, Mapping))))
            actual_sigs = sorted(filter(None, (signature(value) for value in actual_values if isinstance(value, Mapping))))
            if expected_sigs != actual_sigs:
                raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "created size grid could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")

    def _grid_from_doc(self, chart: Mapping[str, Any], grid_id: str, domain_id: Any, *, verified_seller_id: str | None = None) -> dict[str, Any]:
        if str(chart.get("id")) != grid_id:
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "channel response could not be parsed; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
        name_doc = chart.get("names")
        name = name_doc.get(self._site_id) if isinstance(name_doc, Mapping) else None
        grid_filters: dict[str, list[dict[str, Any]]] = {}
        for attr in chart.get("attributes", []) if isinstance(chart.get("attributes"), list) else []:
            if isinstance(attr, Mapping) and isinstance(attr.get("id"), str) and isinstance(attr.get("values"), list):
                grid_filters[attr["id"]] = [self._public_value(value) for value in attr["values"] if isinstance(value, Mapping)]
        rows = []
        for raw in chart.get("rows", []) if isinstance(chart.get("rows"), list) else []:
            if not isinstance(raw, Mapping) or raw.get("id") is None: continue
            row_id = str(raw["id"])
            if row_id.isdigit(): row_id = f"{grid_id}:{row_id}"
            size, filtrable, measurements = None, [], {}
            for attr in raw.get("attributes", []) if isinstance(raw.get("attributes"), list) else []:
                if not isinstance(attr, Mapping) or not isinstance(attr.get("id"), str) or not isinstance(attr.get("values"), list): continue
                values = [self._public_value(value) for value in attr["values"] if isinstance(value, Mapping)]
                if attr["id"] == "SIZE":
                    size = next((value.get("name") for value in values if isinstance(value.get("name"), str)), None)
                elif attr["id"] == "FILTRABLE_SIZE":
                    filtrable = values
                else:
                    measurements[attr["id"]] = values
            if isinstance(size, str): rows.append({"row_id": row_id, "size": size, "filtrable_size": filtrable, "measurements": measurements})
        actual_domain = chart.get("domain_id")
        expected_domain = domain_id.removeprefix(self._site_id + "-") if isinstance(domain_id, str) else None
        if chart.get("site_id") != self._site_id or not isinstance(actual_domain, str) or (expected_domain and actual_domain.removeprefix(self._site_id + "-") != expected_domain):
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "channel response could not be parsed; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
        chart_type = chart.get("type") if isinstance(chart.get("type"), str) else None
        raw_owner_id = self._chart_owner_id(chart)
        owner_id = raw_owner_id if chart_type == "STANDARD" else raw_owner_id or verified_seller_id
        if owner_id is None and chart_type != "STANDARD":
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "channel response could not be parsed; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
        if chart_type != "STANDARD" and verified_seller_id is not None and owner_id != verified_seller_id:
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "channel response could not be fully reconciled; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
        return {"grid_id": grid_id, "name": name if isinstance(name, str) else f"Size grid {grid_id}", "domain_id": actual_domain.removeprefix(self._site_id + "-"), "site_id": self._site_id, "seller_id": owner_id, "type": chart_type, "measure_type": chart.get("measure_type") if isinstance(chart.get("measure_type"), str) else None, "filters": grid_filters, "rows": rows}

    def rename(self, account: ChannelAccountView, grid_id: str, *, name: str) -> dict[str, Any]:
        self._account(account)
        if not isinstance(grid_id, str) or re.fullmatch(r"[0-9]+", grid_id) is None:
            raise ChannelError(ChannelFailureKind.LISTING, "size grid id is invalid", code="size_grid_invalid")
        name = clean_required_free_text(name, field="name", max_length=60)
        if not _valid_chart_name(name):
            raise AdapterInputError("size grid name has an invalid shape", details={"field": "name", "reason": "invalid_shape"})
        try:
            user = self._client.get_current_user(credential_ref=account.credential_ref)
            seller_id = str(user.get("id")) if user.get("id") not in (None, "") else None
            if seller_id is None:
                raise ChannelError(ChannelFailureKind.LISTING, "size grid ownership could not be verified", code="size_grid_owner_unverified")
            current = self._client.get_size_chart(grid_id, credential_ref=account.credential_ref)
            if str(current.get("id")) != grid_id or current.get("site_id") != self._site_id or current.get("type") != "SPECIFIC" or not isinstance(current.get("domain_id"), str):
                raise ChannelError(ChannelFailureKind.LISTING, "size grid does not belong to the configured site", code="size_grid_context_mismatch")
            owner_id = self._chart_owner_id(current)
            if owner_id is not None and owner_id != seller_id:
                raise ChannelError(ChannelFailureKind.LISTING, "size grid does not belong to this account", code="size_grid_owner_mismatch")
            domain = current.get("domain_id")
            attrs = current.get("attributes") if isinstance(current.get("attributes"), list) else []
            owned = self._client.search_size_charts_all(domain_id=str(domain).removeprefix(self._site_id + "-"), seller_id=user.get("id"), attributes=attrs, credential_ref=account.credential_ref).get("charts", [])
            owner_entry = next((item for item in owned if isinstance(item, Mapping) and str(item.get("id")) == grid_id), None)
            if owner_entry is None or not self._seller_search_proves_owner(owned, grid_id, seller_id):
                raise ChannelError(ChannelFailureKind.LISTING, "size grid ownership could not be verified", code="size_grid_owner_unverified")
            for item in owned:
                if not isinstance(item, Mapping) or str(item.get("id")) == grid_id: continue
                other_name = item.get("names", {}).get(self._site_id) if isinstance(item.get("names"), Mapping) else None
                if other_name is None:
                    detail = self._client.get_size_chart(str(item["id"]), credential_ref=account.credential_ref)
                    detail_names = detail.get("names")
                    if not isinstance(detail_names, Mapping):
                        raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "channel response could not be parsed; outcome unknown", method="GET", endpoint="catalog/charts/{id}")
                    other_name = detail_names.get(self._site_id)
                if isinstance(other_name, str) and other_name.casefold() == name.casefold():
                    raise ChannelError(ChannelFailureKind.LISTING, "a size grid with this name already exists", code="size_grid_name_duplicate")
        except (CredentialFailure, TransportFailure, HttpFailure) as exc:
            self._map_error(exc)
        try:
            updated = self._client.rename_size_chart(grid_id, name, credential_ref=account.credential_ref)
        except TransportFailure as exc:
            self._map_error(exc)
        except HttpFailure as exc:
            if exc.status >= 500:
                raise UncertainTransportError(UncertainReasonKind.RESPONSE_LOST, "channel request failed; outcome unknown", method="PUT", endpoint="catalog/charts/{id}") from exc
            self._map_error(exc)
        # Always read back after the write: some successful responses omit rows.
        try:
            reconciled = self._client.get_size_chart(grid_id, credential_ref=account.credential_ref)
        except (CredentialFailure, TransportFailure, HttpFailure) as exc:
            raise self._uncertain_after_write(exc, method="GET") from exc
        reconciled_names = reconciled.get("names")
        if (not isinstance(reconciled_names, Mapping) or reconciled_names.get(self._site_id) != name
                or reconciled.get("type") != "SPECIFIC"
                or (self._chart_owner_id(reconciled) not in (None, seller_id))):
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, "channel response could not be parsed; outcome unknown", method="PUT", endpoint="catalog/charts/{id}")
        return self._grid_from_doc(reconciled, grid_id, current.get("domain_id"), verified_seller_id=seller_id)
