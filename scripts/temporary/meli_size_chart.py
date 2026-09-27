#!/usr/bin/env python3
"""按类目查尺码表必填列，并为 jingjing-mlc 的服装商品创建单行或多行 size grid。

支持的默认类目：

* ``MLC158467 / MLC-T_SHIRTS``：胸围或衣服胸宽；
* ``MLC4964 / MLC-BRAS``：胸围（bust），BODY_MEASURE；
* ``MLC158307 / MLC-SHORTS``：腰围 + 臀围，BODY_MEASURE；
* ``MLC6428 / MLC-PANTIES``：腰围 + 臀围；
* ``MLC440330 / MLC-UNDERPANTS``：腰围 + 臀围；
* ``MLC-LEGGINGS`` 域：腰围 + 臀围。

``--rows-file`` 的 rows 仍支持原来的 ``chest_*_cm`` 字段，并新增
``bust_*_cm``、``waist_*_cm`` 与 ``hip_*_cm`` 字段。
"""

import argparse
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mercado-ops/tool-src/src"))
from mercado_ops.meli.api_client import MeliApiError, _refresh_token, meli_get, meli_post  # noqa: E402

WORKSPACE = Path("/Users/huangweiding/Documents/CodexProject/mercado-ops/mercado-ops/workspace")
STORE = "jingjing-mlc"
CATEGORY = "MLC158467"
SITE = "MLC"
SIZE = "M"  # 当前 V2 计划的 5 个 SKU 均为 M

MEASURE_PROFILES = {
    "MLC-T_SHIRTS": {
        "default_type": "CLOTHING_MEASURE",
        "measurements": ("chest",),
    },
    "MLC-BRAS": {
        "default_type": "BODY_MEASURE",
        "measurements": ("bust",),
    },
    "MLC-PANTIES": {
        "default_type": "BODY_MEASURE",
        "measurements": ("waist", "hip"),
    },
    "MLC-UNDERPANTS": {
        "default_type": "BODY_MEASURE",
        "measurements": ("waist", "hip"),
    },
    "MLC-LEGGINGS": {
        "default_type": "BODY_MEASURE",
        "measurements": ("waist", "hip"),
    },
    "MLC-SHORTS": {
        "default_type": "BODY_MEASURE",
        "measurements": ("waist", "hip"),
    },
}

MEASURE_FIELD_IDS = {
    "BODY_MEASURE": {
        "chest": ("CHEST_CIRCUMFERENCE_FROM", "CHEST_CIRCUMFERENCE_TO"),
        "bust": ("BUST_CIRCUMFERENCE_FROM", "BUST_CIRCUMFERENCE_TO"),
        "waist": ("WAIST_CIRCUMFERENCE_FROM", "WAIST_CIRCUMFERENCE_TO"),
        "hip": ("HIP_CIRCUMFERENCE_FROM", "HIP_CIRCUMFERENCE_TO"),
    },
    "CLOTHING_MEASURE": {
        "chest": ("GARMENT_CHEST_WIDTH_FROM", "GARMENT_CHEST_WIDTH_TO"),
    },
}

ROW_MEASURE_FIELDS = {
    "chest": ("chest_from_cm", "chest_to_cm"),
    "bust": ("bust_from_cm", "bust_to_cm"),
    "waist": ("waist_from_cm", "waist_to_cm"),
    "hip": ("hip_from_cm", "hip_to_cm"),
}


def api(func, *args):
    """旧客户端异常含原始响应；这里只显示 HTTP 状态和官方错误码。"""
    try:
        return func(*args)
    except (MeliApiError, OSError, ValueError, KeyError) as exc:
        raw = str(exc)
        status = re.search(r"\b([45]\d\d)\b", raw)
        codes = re.findall(r'"code"\s*:\s*"([\w.-]+)"', raw)[:5]
        detail = f" HTTP {status.group(1)}" if status else ""
        if codes:
            detail += " [" + ", ".join(dict.fromkeys(codes)) + "]"
        raise RuntimeError("Mercado API 失败" + detail + "；响应原文已隐藏") from None


def schema_attributes(node):
    result = {}

    def visit(value):
        if isinstance(value, dict):
            if isinstance(value.get("id"), str) and "value_type" in value:
                result.setdefault(value["id"], value)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(node)
    return result


def tagged(attribute, tag):
    tags = attribute.get("tags") or []
    return bool(tags.get(tag)) if isinstance(tags, dict) else tag in tags


def category_value(attributes, aid, name):
    attribute = next((item for item in attributes if item.get("id") == aid), None)
    if not attribute:
        raise RuntimeError(f"类目缺少 {aid}")
    value = next((item for item in attribute.get("values", []) if name.casefold() in (
        str(item.get("name", "")).casefold(), str(item.get("id", "")).casefold()
    )), None)
    if not value:
        raise RuntimeError(f"类目 {aid} 不支持 {name}")
    return attribute, {"id": str(value["id"]), "name": value["name"]}


def category_value_or_generic(attributes, aid, name):
    """Resolve a category value, allowing the platform's generic brand hint."""
    try:
        return category_value(attributes, aid, name)
    except RuntimeError:
        if aid != "BRAND":
            raise
        attribute = next((item for item in attributes if item.get("id") == aid), None)
        if not attribute:
            raise
        return attribute, {"name": "Genérica"}


def resolve_measure_profile(domain, requested_type):
    profile = MEASURE_PROFILES.get(domain)
    if not profile:
        if requested_type == "AUTO":
            raise RuntimeError(
                f"未配置 domain {domain} 的测量字段；请用 --measure-type 明确指定测量类型"
            )
        return requested_type, ("chest",)

    measure_type = profile["default_type"] if requested_type == "AUTO" else requested_type
    if measure_type != profile["default_type"]:
        raise RuntimeError(
            f"domain {domain} 只支持 {profile['default_type']}，不能使用 {measure_type}"
        )
    return measure_type, tuple(profile["measurements"])


def measurement_field_ids(measure_type, measurement):
    try:
        return MEASURE_FIELD_IDS[measure_type][measurement]
    except KeyError:
        raise RuntimeError(
            f"{measure_type} 不支持 {measurement} 测量字段"
        ) from None


def template_input(attribute, value):
    return {
        "id": attribute["id"], "name": attribute.get("name", attribute["id"]),
        "value_id": value["id"], "value_name": value["name"], "value_struct": None,
        "values": [{**value, "struct": None}],
        "attribute_group_id": attribute.get("attribute_group_id", "OTHERS"),
        "attribute_group_name": attribute.get("attribute_group_name", "Otros"),
    }


def attribute_with_values(attributes, aid, fallback=None):
    return next((item for item in attributes
                 if item.get("id") == aid and item.get("values")), fallback)


def print_value_list(label, attribute):
    values = attribute.get("values", []) if isinstance(attribute, dict) else []
    value_type = attribute.get("value_type", "unknown") if isinstance(attribute, dict) else "unknown"
    value_kind = "枚举值" if value_type == "list" else "官方建议值"
    print(f"{label} {value_kind}（value_type={value_type}，共 {len(values)} 个）：")
    if not values:
        print("  官方未返回枚举值")
        return
    for value in values:
        value_id = value.get("id")
        print(f"  {value_id if value_id is not None else '(无 ID)'} = {value.get('name', '')}")


def inspect_category(workspace, store, category_id, template_args):
    if not re.fullmatch(r"[A-Z]{3}[0-9]+", category_id):
        raise RuntimeError("类目 ID 格式无效")
    site = category_id[:3]
    category = api(meli_get, f"/categories/{category_id}", workspace, store)
    domain = category.get("settings", {}).get("catalog_domain")
    if not isinstance(domain, str) or not domain.startswith(site + "-"):
        raise RuntimeError("该类目没有有效尺码表 domain")
    category_attrs = api(meli_get, f"/categories/{category_id}/attributes", workspace, store)
    active = api(meli_get, f"/catalog/charts/{site}/configurations/active_domains", workspace, store)
    if domain not in {item.get("domain_id") for item in active.get("domains", [])}:
        raise RuntimeError(f"{domain} 未启用尺码表")
    static = sorted(item["id"] for item in category_attrs
                    if tagged(item, "required") and not tagged(item, "read_only"))
    print(f"类目 {category_id} {category.get('name', '')}；尺码表 domain {domain}（已启用）")
    print("商品静态必填属性：" + ", ".join(static))

    domain_spec = api(meli_get, f"/domains/{domain}/technical_specs", workspace, store)
    domain_fields = schema_attributes(domain_spec.get("input", domain_spec))
    template_ids = sorted(aid for aid, field in domain_fields.items()
                          if tagged(field, "grid_template_required"))
    print("尺码表模板条件：" + (", ".join(template_ids) or "无"))
    for aid in template_ids:
        print_value_list(
            f"--template {aid}",
            attribute_with_values(category_attrs, aid, domain_fields[aid]),
        )
    provided = {}
    for entry in template_args:
        aid, sep, value = entry.partition("=")
        if not sep or not aid or not value or aid in provided:
            raise RuntimeError(f"--template 格式无效或重复：{entry}")
        provided[aid] = value
    if not provided and template_ids:
        print("加 --template ID=值 查询该条件下的尺码表必填列。")
        return
    if set(provided) != set(template_ids):
        raise RuntimeError("需提供全部模板条件：" + ", ".join(template_ids))
    inputs = []
    for aid in template_ids:
        source = attribute_with_values(category_attrs, aid, domain_fields[aid])
        attribute, value = category_value([source], aid, provided[aid])
        inputs.append(template_input(attribute, value))
    grid_spec = api(meli_post, workspace, store,
                    f"/domains/{domain}/technical_specs?section=grids",
                    {"attributes": inputs})
    fields = schema_attributes(grid_spec.get("input", grid_spec))
    filters = sorted(aid for aid, field in fields.items() if tagged(field, "grid_filter"))
    required_filters = sorted(aid for aid in filters
                              if tagged(fields[aid], "required") or aid in template_ids or aid == "BRAND")
    candidates = sorted(aid for aid, field in fields.items() if tagged(field, "main_attribute_candidate"))
    print("尺码表总属性必填：" + (", ".join(required_filters) or "无"))
    print("尺码表总属性可选：" + (", ".join(aid for aid in filters if aid not in required_filters) or "无"))
    print("主尺码列候选：" + ", ".join(candidates))
    for aid in ("SIZE", "FILTRABLE_SIZE"):
        if aid in fields:
            source = fields[aid]
            if not source.get("values"):
                source = attribute_with_values(category_attrs, aid, source)
            print_value_list(aid, source)
    kinds = [kind for kind in ("BODY_MEASURE", "CLOTHING_MEASURE")
             if any(tagged(field, kind) for field in fields.values())] or [""]
    for kind in kinds:
        eligible = {aid: field for aid, field in fields.items()
                    if not tagged(field, "grid_filter") and not tagged(field, "fixed")
                    and not any(tagged(field, other) for other in
                                ("BODY_MEASURE", "CLOTHING_MEASURE") if other != kind)}
        required = sorted(aid for aid, field in eligible.items() if tagged(field, "required"))
        optional_measures = sorted(aid for aid, field in eligible.items()
                                   if field.get("value_type") == "number_unit" and aid not in required)
        print(f"尺码表行必填（{kind or '通用'}）：" + ", ".join(required))
        print("可选测量列：" + (", ".join(optional_measures) or "无"))


def _normalized_cm(value, row_number, field_name, required=True):
    if value is None:
        if required:
            raise RuntimeError(f"第 {row_number} 行缺少 {field_name}")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError(f"第 {row_number} 行 {field_name} 必须是数字")
    value = float(value)
    if not math.isfinite(value) or not 0 < value < 1000:
        raise RuntimeError(f"第 {row_number} 行 {field_name} 必须是 0 到 1000 之间的 cm 数值")
    return value


def normalize_rows(raw_rows):
    if not isinstance(raw_rows, list) or not raw_rows:
        raise RuntimeError("rows 必须是非空数组")
    result = []
    seen_sizes = set()
    for row_number, raw in enumerate(raw_rows, start=1):
        if not isinstance(raw, dict):
            raise RuntimeError(f"第 {row_number} 行必须是对象")
        size = raw.get("size")
        if not isinstance(size, str) or not size.strip():
            raise RuntimeError(f"第 {row_number} 行缺少非空 size")
        size = size.strip()
        size_key = size.casefold()
        if size_key in seen_sizes:
            raise RuntimeError(f"rows 中存在重复尺码：{size}")
        seen_sizes.add(size_key)

        filtrable_sizes = raw.get("filtrable_sizes")
        if filtrable_sizes is not None:
            if not isinstance(filtrable_sizes, list) or not filtrable_sizes:
                raise RuntimeError(f"第 {row_number} 行 filtrable_sizes 必须是非空数组")
            cleaned_filters = []
            seen_filters = set()
            for value in filtrable_sizes:
                if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                    raise RuntimeError(f"第 {row_number} 行 filtrable_sizes 含无效值")
                value = str(value).strip()
                if not value:
                    raise RuntimeError(f"第 {row_number} 行 filtrable_sizes 含空值")
                value_key = value.casefold()
                if value_key in seen_filters:
                    raise RuntimeError(f"第 {row_number} 行 filtrable_sizes 含重复值：{value}")
                seen_filters.add(value_key)
                cleaned_filters.append(value)
            filtrable_sizes = cleaned_filters

        normalized = {"size": size, "filtrable_sizes": filtrable_sizes}
        for measurement, (from_field, to_field) in ROW_MEASURE_FIELDS.items():
            from_value = _normalized_cm(
                raw.get(from_field), row_number, from_field, required=False
            )
            to_value = _normalized_cm(
                raw.get(to_field), row_number, to_field, required=False
            )
            if from_value is None and to_value is not None:
                raise RuntimeError(f"第 {row_number} 行 {to_field} 不能脱离 {from_field}")
            if to_value is not None and to_value < from_value:
                raise RuntimeError(f"第 {row_number} 行 {to_field} 不能小于 {from_field}")
            normalized[from_field] = from_value
            normalized[to_field] = to_value
        result.append(normalized)
    return result


def load_rows_file(path):
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"无法读取 rows 文件：{path}") from exc
    if not isinstance(document, dict) or "rows" not in document:
        raise RuntimeError("rows 文件必须是包含 rows 数组的 JSON 对象")
    return normalize_rows(document["rows"])


def _official_filter_values(field):
    values = field.get("values") if isinstance(field, dict) else None
    if not isinstance(values, list) or not values:
        raise RuntimeError("官方 FILTRABLE_SIZE 未返回可用枚举值")
    lookup = {}
    for value in values:
        if not isinstance(value, dict) or value.get("id") is None:
            continue
        name = str(value.get("name", "")).strip()
        if not name:
            continue
        official = {"id": str(value["id"]), "name": name}
        lookup.setdefault(name.casefold(), official)
        lookup.setdefault(str(value["id"]).casefold(), official)
    if not lookup:
        raise RuntimeError("官方 FILTRABLE_SIZE 枚举值缺少可用 ID/name")
    return lookup


def resolve_filter_values(size, requested, field):
    lookup = _official_filter_values(field)
    if requested is None:
        if size.casefold() in lookup:
            requested = [size]
        else:
            requested = [part.strip() for part in size.split("-")]
            if len(requested) < 2 or any(not part for part in requested):
                raise RuntimeError(
                    f"官方 FILTRABLE_SIZE 不支持 {size}；请在 rows 文件中显式填写 filtrable_sizes"
                )
    if len(requested) > 1 and not tagged(field, "multivalued"):
        raise RuntimeError("官方 FILTRABLE_SIZE 不支持同一行多值（缺少 multivalued）")

    result = []
    seen_ids = set()
    for requested_value in requested:
        official = lookup.get(str(requested_value).casefold())
        if not official:
            raise RuntimeError(
                f"官方 FILTRABLE_SIZE 不支持 {requested_value}（SIZE={size}）"
            )
        if official["id"] in seen_ids:
            raise RuntimeError(f"SIZE={size} 的 FILTRABLE_SIZE 含重复官方值：{requested_value}")
        seen_ids.add(official["id"])
        result.append(official)
    return result


def _measure_attribute(attribute_id, number):
    amount = int(number) if number.is_integer() else number
    return {"id": attribute_id, "values": [
        {"name": f"{amount} cm", "struct": {"number": amount, "unit": "cm"}}
    ]}


def build_chart_rows(rows, fields, measure_type, measurement_keys=("chest",)):
    if "SIZE" not in fields or "FILTRABLE_SIZE" not in fields:
        raise RuntimeError("官方尺码表规格缺少 SIZE 或 FILTRABLE_SIZE")

    measurement_fields = []
    for measurement in measurement_keys:
        measure_from_id, measure_to_id = measurement_field_ids(measure_type, measurement)
        if measure_from_id not in fields:
            raise RuntimeError(f"官方规格缺少 {measure_from_id}")
        measurement_fields.append((measurement, measure_from_id, measure_to_id))

    result = []
    for row_number, row in enumerate(rows, start=1):
        row_attributes = [
            {"id": "SIZE", "values": [{"name": row["size"]}]},
            {
                "id": "FILTRABLE_SIZE",
                "values": resolve_filter_values(
                    row["size"], row.get("filtrable_sizes"), fields["FILTRABLE_SIZE"]
                ),
            },
        ]
        for measurement, measure_from_id, measure_to_id in measurement_fields:
            from_field, to_field = ROW_MEASURE_FIELDS[measurement]
            from_value = row.get(from_field)
            if from_value is None:
                raise RuntimeError(f"第 {row_number} 行缺少 {from_field}")
            row_attributes.append(_measure_attribute(measure_from_id, from_value))

            to_value = row.get(to_field)
            if to_value is not None:
                if measure_to_id not in fields:
                    raise RuntimeError(f"官方规格不支持范围上限 {measure_to_id}")
                row_attributes.append(_measure_attribute(measure_to_id, to_value))
            elif measure_to_id in fields and tagged(fields[measure_to_id], "required"):
                raise RuntimeError(f"第 {row_number} 行缺少 {to_field}")
        result.append({"attributes": row_attributes})
    return result


def chart_body(
    workspace,
    store,
    name,
    measure_type,
    chest_from=None,
    chest_to=None,
    rows=None,
    *,
    category_id=CATEGORY,
    size_label=SIZE,
    gender_label="Mujer",
):
    category = api(meli_get, f"/categories/{category_id}", workspace, store)
    site = category_id[:3]
    domain = category.get("settings", {}).get("catalog_domain")
    if not isinstance(domain, str) or not domain.startswith(site + "-"):
        raise RuntimeError("该类目没有有效尺码表 domain")
    measure_type, measurement_keys = resolve_measure_profile(domain, measure_type)

    if rows is None:
        if chest_from is None:
            raise RuntimeError("建表需要至少一个尺码行")
        rows = normalize_rows([{
            "size": size_label,
            "chest_from_cm": chest_from,
            "chest_to_cm": chest_to,
        }])
    else:
        rows = normalize_rows(rows)

    category_attrs = api(meli_get, f"/categories/{category_id}/attributes", workspace, store)
    gender_attr, gender = category_value(category_attrs, "GENDER", gender_label)
    _, brand = category_value_or_generic(category_attrs, "BRAND", "Generic")
    gender_input = template_input(gender_attr, gender)
    spec = api(meli_post, workspace, store,
               f"/domains/{domain}/technical_specs?section=grids",
               {"attributes": [gender_input]})
    fields = schema_attributes(spec.get("input", spec))
    other_measure_type = ({"BODY_MEASURE", "CLOTHING_MEASURE"} - {measure_type}).pop()
    required = {
        aid for aid, field in fields.items()
        if tagged(field, "required") and not any(
            tagged(field, tag) for tag in ("grid_filter", "fixed", other_measure_type)
        )
    }
    expected = {"SIZE", "FILTRABLE_SIZE"}
    for measurement in measurement_keys:
        measure_from_id, measure_to_id = measurement_field_ids(measure_type, measurement)
        # The platform may expose a supported measurement as optional.  For
        # example, current MLC-PANTIES requires hip-from but exposes waist and
        # both upper bounds as optional.  Validate the actual required schema,
        # then let build_chart_rows include any supplied optional fields.
        for field_id in (measure_from_id, measure_to_id):
            if field_id in fields and tagged(fields[field_id], "required"):
                expected.add(field_id)
    if required != expected:
        raise RuntimeError(f"官方尺码行必填列已变化：{', '.join(sorted(required))}")
    chart_domain = domain.removeprefix(site + "-")
    return {
        "names": {site: name}, "domain_id": chart_domain, "site_id": site,
        "type": "SPECIFIC", "measure_type": measure_type,
        "main_attribute": {"attributes": [{"site_id": site, "id": "SIZE"}]},
        "attributes": [{"id": "BRAND", "values": [brand]},
                       {"id": "GENDER", "values": [gender]}],
        "rows": build_chart_rows(rows, fields, measure_type, measurement_keys),
    }


def search_grids(workspace, store, attrs, category_id=CATEGORY, domain=None):
    if domain is None:
        category = api(meli_get, f"/categories/{category_id}", workspace, store)
        domain = category.get("settings", {}).get("catalog_domain")
    site = category_id[:3]
    if not isinstance(domain, str) or not domain.startswith(site + "-"):
        raise RuntimeError("该类目没有有效尺码表 domain")
    seller = api(meli_get, "/users/me", workspace, store)
    result = api(meli_post, workspace, store, "/catalog/charts/search?offset=0&limit=100", {
        "domain_id": domain.removeprefix(site + "-"), "site_id": site,
        "seller_id": seller["id"],
        "type": "SPECIFIC", "attributes": attrs,
    })
    charts = result.get("charts") if isinstance(result, dict) else None
    if not isinstance(charts, list):
        raise RuntimeError("尺码表搜索响应格式无效")
    return charts


def grid_filters(workspace, store, category_id=CATEGORY, gender_label="Mujer"):
    category_attrs = api(meli_get, f"/categories/{category_id}/attributes", workspace, store)
    _, gender = category_value(category_attrs, "GENDER", gender_label)
    _, brand = category_value_or_generic(category_attrs, "BRAND", "Generic")
    return [{"id": "BRAND", "values": [brand]}, {"id": "GENDER", "values": [gender]}]


def camisola_grid_filters(workspace, store):
    """向后兼容旧函数名；现在也适用于其他服装类目。"""
    return grid_filters(workspace, store, CATEGORY)


def chart_id_from_result(chart):
    chart_id = chart.get("id") if isinstance(chart, dict) else chart
    chart_id = str(chart_id)
    if not chart_id.isdigit():
        raise RuntimeError("尺码表搜索结果含无效 ID")
    return chart_id


def check_same_name(workspace, store, name, attrs, category_id=CATEGORY):
    site = category_id[:3]
    for chart in search_grids(workspace, store, attrs, category_id=category_id):
        chart_id = chart_id_from_result(chart)
        existing = api(meli_get, f"/catalog/charts/{chart_id}", workspace, store)
        if existing.get("names", {}).get(site) == name:
            raise RuntimeError(f"同名尺码表已存在：{chart_id}；请先核对，避免重复创建")


def normalized_row_id(chart_id, raw_row_id):
    raw_row_id = str(raw_row_id)
    if re.fullmatch(rf"{chart_id}:[0-9]+", raw_row_id):
        return raw_row_id
    if raw_row_id.isdigit():
        return f"{chart_id}:{raw_row_id}"
    return None


def compact_attributes(attributes):
    result = []
    for attribute in attributes if isinstance(attributes, list) else []:
        if not isinstance(attribute, dict) or not isinstance(attribute.get("id"), str):
            continue
        values = []
        for value in attribute.get("values", []):
            if not isinstance(value, dict):
                continue
            compact = {
                key: value[key] for key in ("id", "name", "struct")
                if value.get(key) is not None
            }
            values.append(compact)
        result.append({"id": attribute["id"], "values": values})
    return result


def get_grid(workspace, store, chart_id):
    chart = api(meli_get, f"/catalog/charts/{chart_id}", workspace, store)
    if not isinstance(chart, dict) or str(chart.get("id")) != chart_id:
        raise RuntimeError("尺码表查询响应与请求 ID 不匹配")
    rows = []
    for row in chart.get("rows", []):
        if not isinstance(row, dict):
            continue
        rows.append({
            "SIZE_GRID_ROW_ID": normalized_row_id(chart_id, row.get("id")),
            "attributes": compact_attributes(row.get("attributes")),
        })
    return {
        "SIZE_GRID_ID": chart_id,
        "name": chart.get("names", {}).get(chart.get("site_id", SITE), ""),
        "site_id": chart.get("site_id"),
        "domain_id": chart.get("domain_id"),
        "type": chart.get("type"),
        "measure_type": chart.get("measure_type"),
        "attributes": compact_attributes(chart.get("attributes")),
        "rows": rows,
    }


def list_grids(workspace, store, category_id=CATEGORY, gender_label="Mujer"):
    charts = search_grids(
        workspace,
        store,
        grid_filters(workspace, store, category_id, gender_label),
        category_id,
    )
    print(f"匹配 {category_id} / {gender_label} / Genérica 的尺码表：{len(charts)}")
    for result in charts:
        chart_id = chart_id_from_result(result)
        chart = get_grid(workspace, store, chart_id)
        print(f"  SIZE_GRID_ID={chart_id}  name={chart['name']}  measure_type={chart['measure_type']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=WORKSPACE)
    parser.add_argument("--store", default=STORE)
    parser.add_argument("--category-id", default=CATEGORY, help="创建/搜索时使用的 MLC 类目 ID")
    query = parser.add_mutually_exclusive_group()
    query.add_argument("--inspect-category", metavar="MLC类目ID", help="只读查询类目与尺码表必填项")
    query.add_argument("--list-grids", action="store_true", help="搜索当前账号的相关尺码表")
    query.add_argument("--grid-id", metavar="SIZE_GRID_ID", help="按 ID 查询尺码表及行 ID")
    parser.add_argument("--template", action="append", default=[], metavar="ID=值", help="检查条件，可重复")
    parser.add_argument("--name", default="Camisola mujer talla unica")
    parser.add_argument("--gender", default="Mujer", help="类目性别模板值，例如 Mujer 或 Hombre")
    parser.add_argument("--size-label", default=SIZE, help="卖家尺码名称，例如 M 或 Única")
    parser.add_argument("--filtrable-sizes", help="系统筛选尺码，逗号分隔，例如 M,L,XL,2XL")
    parser.add_argument("--measure-type", choices=["AUTO", "BODY_MEASURE", "CLOTHING_MEASURE"],
                        default="AUTO")
    parser.add_argument("--chest-from-cm", type=float, help="胸围或衣服胸宽范围下限，单位 cm")
    parser.add_argument("--chest-to-cm", type=float, help="胸围或衣服胸宽范围上限，单位 cm")
    parser.add_argument("--chest-width-cm", type=float,
                        help="兼容参数：单个衣服胸宽，等同 CLOTHING_MEASURE 的 --chest-from-cm")
    parser.add_argument("--bust-from-cm", type=float,
                        help="胸围范围下限，单位 cm（BODY_MEASURE，如 MLC-BRAS）")
    parser.add_argument("--bust-to-cm", type=float, help="胸围范围上限，单位 cm（BODY_MEASURE）")
    parser.add_argument("--waist-from-cm", type=float, help="腰围范围下限，单位 cm")
    parser.add_argument("--waist-to-cm", type=float, help="腰围范围上限，单位 cm")
    parser.add_argument("--hip-from-cm", type=float, help="臀围范围下限，单位 cm")
    parser.add_argument("--hip-to-cm", type=float, help="臀围范围上限，单位 cm")
    parser.add_argument("--rows-file", type=Path, metavar="JSON",
                        help="多尺码 rows JSON 文件；每行可包含 chest/waist/hip 测量")
    parser.add_argument("--refresh-token", action="store_true", help="刷新本地 token；单独使用时只刷新")
    parser.add_argument("--apply", action="store_true", help="真正创建尺码表；不加则预览请求")
    args = parser.parse_args()
    try:
        workspace = args.workspace.expanduser().resolve()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", args.store):
            raise RuntimeError("店铺键格式无效")
        if args.refresh_token:
            api(_refresh_token, workspace, args.store)
            print("本地 token 已刷新，凭证未输出。")
        if args.inspect_category:
            if args.rows_file is not None or any(value is not None for value in
                                                 (args.chest_width_cm, args.chest_from_cm,
                                                  args.chest_to_cm, args.bust_from_cm,
                                                  args.bust_to_cm, args.waist_from_cm,
                                                  args.waist_to_cm, args.hip_from_cm,
                                                  args.hip_to_cm)) or args.apply:
                raise RuntimeError("品类检查不能与建表参数同时使用")
            inspect_category(workspace, args.store, args.inspect_category, args.template)
            return 0
        if args.list_grids or args.grid_id:
            if args.template or args.rows_file is not None or args.apply or any(
                    value is not None for value in
                    (args.chest_width_cm, args.chest_from_cm, args.chest_to_cm,
                     args.bust_from_cm, args.bust_to_cm,
                     args.waist_from_cm, args.waist_to_cm, args.hip_from_cm,
                     args.hip_to_cm)):
                raise RuntimeError("尺码表查询不能与检查模板或建表参数同时使用")
            if args.list_grids:
                list_grids(workspace, args.store, args.category_id, args.gender)
            else:
                if not str(args.grid_id).isdigit():
                    raise RuntimeError("SIZE_GRID_ID 必须是纯数字")
                print(json.dumps(get_grid(workspace, args.store, str(args.grid_id)),
                                 ensure_ascii=False, indent=2))
            return 0
        if args.template:
            raise RuntimeError("--template 仅用于 --inspect-category")
        measure_args = (
            args.chest_width_cm, args.chest_from_cm, args.chest_to_cm,
            args.bust_from_cm, args.bust_to_cm,
            args.waist_from_cm, args.waist_to_cm, args.hip_from_cm, args.hip_to_cm,
        )
        if args.rows_file is not None:
            if any(value is not None for value in measure_args):
                raise RuntimeError("--rows-file 不能与直接测量参数同时使用")
            rows = load_rows_file(args.rows_file.expanduser())
            chest_from = chest_to = None
        else:
            chest_from = args.chest_from_cm
            if args.chest_width_cm is not None:
                if args.measure_type == "BODY_MEASURE":
                    raise RuntimeError("--chest-width-cm 仅适用于 CLOTHING_MEASURE")
                if chest_from is not None:
                    raise RuntimeError("--chest-width-cm 与 --chest-from-cm 不能同时使用")
                chest_from = args.chest_width_cm
            direct_measurements = {
                "chest_from_cm": chest_from,
                "chest_to_cm": args.chest_to_cm,
                "bust_from_cm": args.bust_from_cm,
                "bust_to_cm": args.bust_to_cm,
                "waist_from_cm": args.waist_from_cm,
                "waist_to_cm": args.waist_to_cm,
                "hip_from_cm": args.hip_from_cm,
                "hip_to_cm": args.hip_to_cm,
            }
            if not any(value is not None for value in direct_measurements.values()):
                if args.refresh_token and not args.apply:
                    return 0
                raise RuntimeError(
                    "建表需要 --rows-file 或至少一个 chest/bust/waist/hip 测量参数"
                )
            filtrable_sizes = None
            if args.filtrable_sizes is not None:
                filtrable_sizes = [item.strip() for item in args.filtrable_sizes.split(",")]
                if not filtrable_sizes or any(not item for item in filtrable_sizes):
                    raise RuntimeError("--filtrable-sizes 必须是非空的逗号分隔列表")
            direct_measurements["size"] = args.size_label
            direct_measurements["filtrable_sizes"] = filtrable_sizes
            rows = normalize_rows([{
                **direct_measurements,
            }])
            chest_to = args.chest_to_cm
        if not 1 <= len(args.name) <= 60 or not all(c.isalnum() or c == " " for c in args.name):
            raise RuntimeError("尺码表名称格式无效（最多 60 个字母、数字或空格）")
        body = chart_body(
            workspace, args.store, args.name, args.measure_type,
            chest_from, chest_to, rows,
            category_id=args.category_id,
            size_label=args.size_label,
            gender_label=args.gender,
        )
        print("建表请求：" + json.dumps(body, ensure_ascii=False))
        if not args.apply:
            print("仅预览；加 --apply 才会建表。")
            return 0
        check_same_name(
            workspace, args.store, args.name, body["attributes"], args.category_id
        )
        try:
            created = api(meli_post, workspace, args.store, "/catalog/charts", body)
        except RuntimeError as exc:
            raise RuntimeError(f"{exc}；提交结果未确认，请先搜索平台再重试") from None
        chart_id = str(created.get("id", ""))
        if not chart_id.isdigit():
            raise RuntimeError("建表返回的 ID 无效；请先搜索平台，勿直接重试")
        print(f"SIZE_GRID_ID={chart_id}")
        chart = api(meli_get, f"/catalog/charts/{chart_id}", workspace, args.store)
        chart_rows = chart.get("rows", []) if isinstance(chart, dict) else []
        row_ids = []
        for row_spec in rows:
            matches = [row for row in chart_rows if isinstance(row, dict) and any(
                attr.get("id") == "SIZE" and any(
                    value.get("name") == row_spec["size"]
                    for value in attr.get("values", [])
                    if isinstance(value, dict)
                )
                for attr in row.get("attributes", [])
                if isinstance(attr, dict)
            )]
            if len(matches) != 1:
                raise RuntimeError(
                    f"已建表，但尺码 {row_spec['size']} 的行 ID 校验失败；请人工查询该表，不要重建"
                )
            row_id = normalized_row_id(chart_id, matches[0].get("id", ""))
            if row_id is None:
                raise RuntimeError(
                    f"已建表，但尺码 {row_spec['size']} 的行 ID 格式无效；请人工查询该表，不要重建"
                )
            row_ids.append((row_spec["size"], row_id))
        if len(row_ids) == 1:
            print(f"SIZE_GRID_ROW_ID={row_ids[0][1]}")
        else:
            for size, row_id in row_ids:
                print(f"SIZE_GRID_ROW_ID size={size} row={row_id}")
        return 0
    except RuntimeError as exc:
        print(f"已停止：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
