#!/usr/bin/env python3
"""临时 MLC 尺码表工具；inspect 查必填列，create 默认预览，--apply 才建表。"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.error import URLError

SOURCE = Path(__file__).resolve().parents[2] / "mercado-ops" / "tool-src" / "src"
sys.path.insert(0, str(SOURCE))

from mercado_ops.meli.api_client import (  # noqa: E402
    MeliApiError,
    _refresh_token,
    meli_get_response,
    meli_post,
)

DEFAULT_WORKSPACE = Path(
    "/Users/huangweiding/Documents/CodexProject/mercado-ops/mercado-ops/workspace"
)
IDENTIFIER = re.compile(r"^[A-Z][A-Z0-9_]*$")
ERROR_CODE = re.compile(r'"code"\s*:\s*"([a-zA-Z0-9_.-]{1,100})"')


class FlowError(Exception):
    pass


def api_error(exc: Exception) -> FlowError:
    """旧 client 的异常可能含官方原文；仅保留状态码和稳定错误码。"""
    raw = str(exc)
    status = re.search(r"\b([45][0-9]{2})\b", raw)
    codes = list(dict.fromkeys(ERROR_CODE.findall(raw)))[:8]
    suffix = f" HTTP {status.group(1)}" if status else ""
    if codes:
        suffix += " [" + ", ".join(codes) + "]"
    return FlowError("Mercado API 失败" + suffix + "；未显示响应原文")


def get(path: str, workspace: Path, store: str):
    try:
        response = meli_get_response(path, workspace, store)
    except (MeliApiError, URLError, OSError, ValueError) as exc:
        raise api_error(exc) from None
    if not 200 <= response.status < 300:
        raise FlowError(f"Mercado GET 失败 HTTP {response.status}")
    return response.body


def post(path: str, body: dict, workspace: Path, store: str):
    try:
        return meli_post(workspace, store, path, body)
    except (MeliApiError, URLError, OSError, ValueError) as exc:
        raise api_error(exc) from None


def refresh(workspace: Path, store: str) -> None:
    try:
        _refresh_token(workspace, store)
    except (MeliApiError, URLError, OSError, KeyError, ValueError) as exc:
        raise api_error(exc) from None
    print("Token 已刷新并写回本地 workspace；凭证值未输出。")


def attributes(document: object) -> dict[str, dict]:
    """扁平化官方 technical_specs 的 input/groups/components/attributes 树。"""
    found: dict[str, dict] = {}

    def visit(node: object) -> None:
        if isinstance(node, dict):
            aid = node.get("id")
            if isinstance(aid, str) and "value_type" in node:
                # input 里的可填写约束应优先于 output 的同名展示字段。
                found.setdefault(aid, node)
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(document)
    return found


def has_tag(attribute: dict, tag: str) -> bool:
    tags = attribute.get("tags", ())
    return bool(tags.get(tag)) if isinstance(tags, dict) else tag in (tags or ())


def assignments(raw: list[str], *, rows: bool = False) -> dict[str, str]:
    result: dict[str, str] = {}
    for argument in raw:
        for pair in argument.split(",") if rows else (argument,):
            key, separator, value = pair.partition("=")
            key, value = key.strip(), value.strip()
            if not separator or not IDENTIFIER.fullmatch(key) or not value or key in result:
                raise FlowError(f"参数格式无效或重复：{key}")
            result[key] = value
    return result


def choose(attribute: dict, label: str, raw: str) -> list[dict]:
    options = attribute.get("values") or []
    if not raw:
        raise FlowError(f"缺少 {label}")
    names = [part.strip() for part in raw.split("|")]
    if len(names) > 1 and not has_tag(attribute, "multivalued"):
        raise FlowError(f"{label} 不是多选字段")
    result: list[dict] = []
    for name in names:
        if not name:
            raise FlowError(f"{label} 有空值")
        match = next(
            (item for item in options if name.casefold() in
             (str(item.get("name", "")).casefold(), str(item.get("id", "")).casefold())),
            None,
        )
        if match:
            result.append({"id": str(match["id"]), "name": str(match["name"])})
        elif attribute.get("value_type") == "list":
            raise FlowError(f"{label} 的值不在官方列表中：{name}")
        else:
            result.append({"name": name})
    return result


def measurement(attribute: dict, label: str, raw: str) -> list[dict]:
    try:
        number = float(raw)
    except ValueError:
        raise FlowError(f"{label} 必须是数字") from None
    if not 0 < number < 1000:
        raise FlowError(f"{label} 必须在 0 到 1000 cm 之间")
    if "cm" not in {unit.get("id") for unit in attribute.get("units", [])}:
        raise FlowError(f"{label} 当前官方规格不支持 cm")
    number = int(number) if number.is_integer() else number
    return [{"name": f"{number} cm", "struct": {"number": number, "unit": "cm"}}]


def required_item_attributes(category_attributes: list[dict]) -> list[str]:
    return sorted(
        item["id"] for item in category_attributes
        if has_tag(item, "required") and not has_tag(item, "read_only")
    )


def category_context(workspace: Path, store: str, category_id: str):
    category = get(f"/categories/{category_id}", workspace, store)
    if not isinstance(category, dict) or category.get("id") != category_id:
        raise FlowError("官方类目响应不匹配")
    site = category_id[:3]
    domain = category.get("settings", {}).get("catalog_domain") or category.get("settings", {}).get("domain_id")
    if not isinstance(domain, str) or not domain.startswith(site + "-"):
        raise FlowError("品类没有有效的站点 domain")
    category_attrs = get(f"/categories/{category_id}/attributes", workspace, store)
    if not isinstance(category_attrs, list):
        raise FlowError("官方类目属性响应无效")
    active = get(f"/catalog/charts/{site}/configurations/active_domains", workspace, store)
    active_ids = {item.get("domain_id") for item in active.get("domains", [])} if isinstance(active, dict) else set()
    if domain not in active_ids:
        raise FlowError(f"{domain} 未出现在 {site} 已启用尺码表 domain 中")
    return category, category_attrs, site, domain


def chart_specs(workspace: Path, store: str, domain: str, category_attrs: list[dict], provided: dict[str, str]):
    domain_doc = get(f"/domains/{domain}/technical_specs", workspace, store)
    template_attrs = [item for item in attributes(domain_doc).values() if has_tag(item, "grid_template_required")]
    category_by_id = {item["id"]: item for item in category_attrs if isinstance(item, dict) and "id" in item}
    template_ids = {item["id"] for item in template_attrs}
    if set(provided) != template_ids:
        raise FlowError("模板条件需精确提供：" + ", ".join(sorted(template_ids)))
    selected: dict[str, list[dict]] = {}
    request_attrs = []
    for attr in template_attrs:
        aid = attr["id"]
        source = category_by_id.get(aid, attr)
        values = choose(source, f"模板条件 {aid}", provided[aid])
        selected[aid] = values
        first = values[0]
        request_attrs.append({
            "id": aid, "name": source.get("name", aid),
            "value_id": first.get("id"), "value_name": first["name"],
            "value_struct": None,
            "values": [{**first, "struct": None}],
            "attribute_group_id": source.get("attribute_group_id", "OTHERS"),
            "attribute_group_name": source.get("attribute_group_name", "Otros"),
        })
    grid_doc = post(
        f"/domains/{domain}/technical_specs?section=grids",
        {"attributes": request_attrs}, workspace, store,
    )
    grid_attrs = attributes(grid_doc)
    if not grid_attrs:
        raise FlowError("官方没有返回可用的尺码表字段")
    return grid_attrs, selected, category_by_id


def general_attributes(grid_attrs: dict[str, dict], selected: dict, category_by_id: dict, provided: dict[str, str]):
    values = dict(selected)
    if set(provided) & set(selected):
        raise FlowError("--filter 不应重复 --template 字段：" + ", ".join(sorted(set(provided) & set(selected))))
    allowed = {aid for aid, attr in grid_attrs.items() if has_tag(attr, "grid_filter")}
    if set(provided) - allowed:
        raise FlowError("--filter 包含非尺码表筛选字段：" + ", ".join(sorted(set(provided) - allowed)))
    for aid, attr in grid_attrs.items():
        if aid in values:
            continue
        if has_tag(attr, "grid_filter") and (has_tag(attr, "required") or aid == "BRAND"):
            if has_tag(attr, "fixed"):
                fixed = attr.get("values") or []
                if len(fixed) != 1:
                    raise FlowError(f"无法确定固定值 {aid}")
                values[aid] = [{"id": str(fixed[0]["id"]), "name": str(fixed[0]["name"])}]
            else:
                source = category_by_id.get(aid, attr)
                values[aid] = choose(source, f"尺码表条件 {aid}", provided.get(aid, ""))
    if "BRAND" in grid_attrs and "BRAND" not in values:
        values["BRAND"] = choose(category_by_id.get("BRAND", grid_attrs["BRAND"]), "品牌 BRAND", provided.get("BRAND", ""))
    for aid, raw in provided.items():
        if aid not in values:
            values[aid] = choose(category_by_id.get(aid, grid_attrs[aid]), aid, raw)
    return [{"id": aid, "values": value} for aid, value in sorted(values.items())]


def row_attributes(grid_attrs: dict[str, dict], measure_type: str) -> list[str]:
    result = []
    for aid, attr in grid_attrs.items():
        if has_tag(attr, "grid_filter") or has_tag(attr, "fixed"):
            continue
        if has_tag(attr, "BODY_MEASURE") and measure_type != "BODY_MEASURE":
            continue
        if has_tag(attr, "CLOTHING_MEASURE") and measure_type != "CLOTHING_MEASURE":
            continue
        if has_tag(attr, "required") or has_tag(attr, "main_attribute_candidate"):
            result.append(aid)
    return result


def build_rows(grid_attrs: dict[str, dict], measure_type: str, site: str, main: str | None, row_docs: list[dict[str, str]]):
    candidates = [aid for aid, attr in grid_attrs.items() if has_tag(attr, "main_attribute_candidate")]
    if not candidates:
        raise FlowError("官方没有返回主尺码候选列")
    if main is None and len(candidates) == 1:
        main = candidates[0]
    if main not in candidates:
        raise FlowError("请用 --main-attribute 选一个官方候选列：" + ", ".join(candidates))
    required = set(row_attributes(grid_attrs, measure_type))
    required = {aid for aid in required if aid == main or not has_tag(grid_attrs[aid], "main_attribute_candidate")}
    if not 1 <= len(row_docs) <= 75:
        raise FlowError("请用 --row 提供 1 到 75 个尺码行")
    rows = []
    sizes = []
    for index, row_doc in enumerate(row_docs):
        if required - set(row_doc):
            raise FlowError(f"第 {index + 1} 行缺必填字段：" + ", ".join(sorted(required - set(row_doc))))
        entries = []
        for aid, raw in row_doc.items():
            if aid not in grid_attrs:
                raise FlowError(f"第 {index + 1} 行含官方未定义字段：{aid}")
            attr = grid_attrs[aid]
            if has_tag(attr, "grid_filter") or has_tag(attr, "fixed"):
                raise FlowError(f"{aid} 是尺码表总属性，不能放在行中")
            for other in ("BODY_MEASURE", "CLOTHING_MEASURE"):
                if has_tag(attr, other) and other != measure_type:
                    raise FlowError(f"{aid} 与 {measure_type} 量法冲突")
            if attr.get("value_type") == "number_unit":
                values = measurement(attr, aid, raw)
            else:
                values = choose(attr, aid, raw)
            entries.append({"id": aid, "values": values})
            if aid == main:
                sizes.append(values[0]["name"])
        rows.append({"attributes": entries})
    if len(set(sizes)) != len(sizes):
        raise FlowError("主尺码行不能重复")
    return {"attributes": [{"site_id": site, "id": main}]}, rows, sizes


def choose_measure_type(grid_attrs: dict[str, dict], provided: str | None) -> str | None:
    choices = [kind for kind in ("BODY_MEASURE", "CLOTHING_MEASURE")
               if any(has_tag(attr, kind) for attr in grid_attrs.values())]
    if not choices:
        if provided:
            raise FlowError("当前 domain 没有人体/衣服量法选项")
        return None
    selected = provided or (choices[0] if len(choices) == 1 else "")
    if selected not in choices:
        raise FlowError("请用 --measure-type 选择：" + ", ".join(choices))
    return selected


def search_charts(workspace: Path, store: str, domain: str, site: str, general: list[dict]):
    user = get("/users/me", workspace, store)
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        raise FlowError("无法读取当前卖家 ID")
    result = post("/catalog/charts/search?offset=0&limit=100", {
        "domain_id": domain.removeprefix(site + "-"), "site_id": site,
        "seller_id": user["id"], "type": "SPECIFIC", "attributes": general,
    }, workspace, store)
    if not isinstance(result, dict) or not isinstance(result.get("charts"), list):
        raise FlowError("现有尺码表搜索响应无效")
    return result["charts"]


def verified_row_ids(chart_id: str, main: str, sizes: list[str], official: object) -> dict[str, str]:
    if not isinstance(official, dict) or not isinstance(official.get("rows"), list):
        raise FlowError("读取校验未返回尺码行")
    mapping = {}
    for row in official["rows"]:
        if not isinstance(row, dict):
            raise FlowError("尺码行格式无效")
        raw_id = str(row.get("id", ""))
        if raw_id.startswith(chart_id + ":"):
            row_id = raw_id
        elif raw_id.isdigit():
            row_id = chart_id + ":" + raw_id
        else:
            raise FlowError("官方尺码行缺少有效 ID")
        row_attrs = row.get("attributes")
        if not isinstance(row_attrs, list):
            raise FlowError("官方尺码行属性格式无效")
        main_values = [
            attr.get("values") for attr in row_attrs
            if isinstance(attr, dict) and attr.get("id") == main
        ]
        if len(main_values) != 1 or not isinstance(main_values[0], list) or not main_values[0]:
            raise FlowError("官方尺码行缺少主尺码")
        size = main_values[0][0].get("name") if isinstance(main_values[0][0], dict) else None
        if not isinstance(size, str) or size in mapping:
            raise FlowError("官方主尺码无效或重复")
        mapping[size] = row_id
    if set(mapping) != set(sizes) or len(mapping) != len(sizes):
        raise FlowError("官方返回的主尺码与请求不一致")
    return mapping


def run(args: argparse.Namespace) -> None:
    workspace = args.workspace.expanduser().resolve()
    store = args.store
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", store):
        raise FlowError("店铺键格式无效")
    if args.command == "refresh-token":
        refresh(workspace, store)
        return
    if not re.fullmatch(r"[A-Z]{3}[0-9]+", args.category):
        raise FlowError("类目 ID 格式无效")
    if args.refresh_token:
        refresh(workspace, store)
    category, category_attrs, site, domain = category_context(workspace, store, args.category)
    print(f"类目：{category['id']} {category.get('name', '')}；domain：{domain}")
    print("商品静态必填属性：" + ", ".join(required_item_attributes(category_attrs)))
    templates = assignments(args.template)
    if args.command == "inspect" and not templates:
        domain_attrs = attributes(get(f"/domains/{domain}/technical_specs", workspace, store))
        required_templates = [aid for aid, attr in domain_attrs.items() if has_tag(attr, "grid_template_required")]
        if required_templates:
            print("尺码表模板条件：" + ", ".join(required_templates))
            print("加 --template ID=值 可继续查询按条件细分的尺码表必填列。")
            return
    grid_attrs, selected, category_by_id = chart_specs(workspace, store, domain, category_attrs, templates)
    measure_type = choose_measure_type(grid_attrs, args.measure_type) if args.command == "create" else None
    kinds = [measure_type] if measure_type else [
        kind for kind in ("BODY_MEASURE", "CLOTHING_MEASURE")
        if any(has_tag(attr, kind) for attr in grid_attrs.values())
    ] or [""]
    for kind in kinds:
        required = row_attributes(grid_attrs, kind or "")
        print(f"尺码表行必填（{kind or '通用'}）：" + ", ".join(required))
        print("可选测量列：" + ", ".join(
            aid for aid, attr in grid_attrs.items()
            if aid not in required and (not kind or has_tag(attr, kind))
            and attr.get("value_type") == "number_unit"
        ))
    if args.command == "inspect":
        return
    general = general_attributes(grid_attrs, selected, category_by_id, assignments(args.filter))
    charts = search_charts(workspace, store, domain, site, general)
    print(f"同卖家、domain 和筛选条件下现有尺码表：{len(charts)}")
    for chart in charts[:10]:
        if isinstance(chart, dict):
            print(f"  {chart.get('id')}  {chart.get('names', {}).get(site, '')}")
        else:
            print(f"  {chart}")
    if charts and not args.force_new:
        raise FlowError("已有候选尺码表；先核对能否复用，确需新建可加 --force-new")
    name = args.name
    if not 1 <= len(name) <= 60 or not all(char.isalnum() or char == " " for char in name):
        raise FlowError("尺码表名称不符合官方格式")
    main_attribute, rows, sizes = build_rows(
        grid_attrs, measure_type or "", site, args.main_attribute,
        [assignments([raw], rows=True) for raw in args.row],
    )
    body = {
        "names": {site: name}, "domain_id": domain.removeprefix(site + "-"),
        "site_id": site, "type": "SPECIFIC", "main_attribute": main_attribute,
        "attributes": general, "rows": rows,
    }
    if measure_type:
        body["measure_type"] = measure_type
    print("\n建表请求预览（不含凭证）：")
    print(json.dumps(body, ensure_ascii=False, indent=2))
    if not args.apply:
        print("\n仅预览；加 --apply 后再次运行，才可创建尺码表。")
        return
    try:
        created = post("/catalog/charts", body, workspace, store)
    except FlowError as exc:
        raise FlowError(f"{exc}；建表结果未确认，请先搜索平台再决定是否重试") from None
    chart_id = str(created.get("id", "")) if isinstance(created, dict) else ""
    if not chart_id.isdigit():
        raise FlowError("建表响应没有有效 chart id；请先搜索平台确认结果，勿盲目重试")
    print(f"创建成功：SIZE_GRID_ID={chart_id}")
    try:
        official = get(f"/catalog/charts/{chart_id}", workspace, store)
        row_mapping = verified_row_ids(chart_id, args.main_attribute or main_attribute["attributes"][0]["id"], sizes, official)
        for size in sizes:
            print(f"  SIZE={size} → SIZE_GRID_ROW_ID={row_mapping[size]}")
        print("回填值：" + json.dumps({
            "SIZE_GRID_ID": chart_id,
            "SIZE_GRID_ROW_ID_BY_SIZE": row_mapping,
        }, ensure_ascii=False))
    except FlowError as exc:
        print(f"创建已成功，后续读取校验失败：{exc}。不要重建。")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="先用 inspect --category MLC158467 查看模板条件；\n"
               "再用 inspect --category MLC158467 --template GENDER=Mujer 查看尺码行必填列。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    parser.add_argument("--store", default="jingjing-mlc")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("refresh-token", help="显式刷新本地 workspace token")
    for name in ("inspect", "create"):
        command = sub.add_parser(name)
        command.add_argument("--category", required=True)
        command.add_argument("--template", action="append", default=[], metavar="ID=值")
        command.add_argument("--refresh-token", action="store_true")
        if name == "create":
            command.add_argument("--filter", action="append", default=[], metavar="ID=值")
            command.add_argument("--name", required=True, help="尺码表名称，字母数字和空格，最多 60 字符")
            command.add_argument("--measure-type", choices=["BODY_MEASURE", "CLOTHING_MEASURE"])
            command.add_argument("--main-attribute", help="多个主尺码候选列时必填")
            command.add_argument("--row", action="append", required=True, metavar="ID=值,ID=值")
            command.add_argument("--apply", action="store_true")
            command.add_argument("--force-new", action="store_true")
    try:
        run(parser.parse_args())
    except (FlowError, KeyboardInterrupt, EOFError) as exc:
        print(f"已停止：{exc if isinstance(exc, FlowError) else '用户取消'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
