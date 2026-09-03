"""Output formatting and probe-state persistence helpers."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ripley_ops.clients.seller_api import ApiResponse
from ripley_ops.runtime.paths import probes_dir, validation_reports_dir


def format_probe_output(summary: dict[str, Any], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(summary, indent=2, ensure_ascii=False)

    rows = []
    for name, payload in summary["results"].items():
        rows.append([name, str(payload.get("status_code", "")), _detail_for(name, payload)])

    if fmt == "md":
        lines = ["# Ripley Store Probe", ""]
        lines.append("| endpoint | status | detail |")
        lines.append("| --- | --- | --- |")
        for row in rows:
            lines.append("| " + " | ".join(row) + " |")
        return "\n".join(lines)

    return _format_table(["endpoint", "status", "detail"], rows)


def save_probe_summary(
    store_key: str,
    summary: dict[str, Any],
    *,
    workspace_dir: str | None = None,
) -> Path:
    path = probes_dir(store_key, workspace_dir) / "store-probe.latest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def save_probe_raw(
    store_key: str,
    summary: dict[str, Any],
    captures: dict[str, ApiResponse],
    *,
    workspace_dir: str | None = None,
) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = probes_dir(store_key, workspace_dir) / "runs" / f"{stamp}-store-probe"
    run_dir.mkdir(parents=True, exist_ok=True)

    (run_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    for name, response in captures.items():
        (run_dir / f"{name}.headers.json").write_text(
            json.dumps(response.headers, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        body_path = run_dir / f"{name}.body"
        body_path.write_text(response.raw_text, encoding="utf-8")
    return run_dir


def format_catalog_cache_output(summary: dict[str, Any], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(summary, indent=2, ensure_ascii=False)
    rows = [[name, str(count)] for name, count in summary["counts"].items()]
    if fmt == "md":
        lines = ["# Ripley Catalog Cache", "", f"Snapshot: `{summary['snapshot_id']}`", ""]
        lines.extend(["| resource | count |", "| --- | --- |"])
        lines.extend(f"| {name} | {count} |" for name, count in rows)
        return "\n".join(lines)
    return _format_table(["resource", "count"], rows) + f"\n\nSnapshot: {summary['snapshot_id']}"


def format_import_validation_output(report: dict[str, Any], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(report, indent=2, ensure_ascii=False)
    errors = report["errors"]
    if fmt == "md":
        verdict = "VALID" if report["summary"]["valid"] else "INVALID"
        lines = [f"# Ripley Import Validation: {verdict}", ""]
        lines.append(f"Products: {report['summary']['product_count']}; errors: {report['summary']['error_count']}")
        if errors:
            lines.extend(["", "| index | sku | field | code | message |", "| --- | --- | --- | --- | --- |"])
            for error in errors:
                lines.append(
                    "| {product_index} | {sku_seller} | {field} | {code} | {message} |".format(**error)
                )
        return "\n".join(lines)
    status = "VALID" if report["summary"]["valid"] else "INVALID"
    rows = [
        [
            str(error["product_index"]),
            str(error["sku_seller"] or ""),
            error["field"],
            error["code"],
            error["message"],
        ]
        for error in errors
    ]
    header = f"{status}: {report['summary']['product_count']} product(s), {report['summary']['error_count']} error(s)"
    return header if not rows else header + "\n\n" + _format_table(["index", "sku", "field", "code", "message"], rows)


def save_import_validation_report(
    store_key: str,
    report: dict[str, Any],
    *,
    workspace_dir: str | None = None,
) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = validation_reports_dir(store_key, workspace_dir) / f"{stamp}-validate-import.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def format_publish_prepare_output(summary: dict[str, Any], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(summary, indent=2, ensure_ascii=False)
    status = "VALID" if summary["validation"]["valid"] else "INVALID"
    lines = [
        f"{status}: prepared {summary['product_key']}",
        f"Draft: {summary['draft_path']}",
        f"Validation report: {summary['validation_report_path']}",
    ]
    errors = summary["errors"]
    if not errors:
        return "\n".join(lines)
    if fmt == "md":
        lines.extend(["", "| field | code | message |", "| --- | --- | --- |"])
        lines.extend(f"| {item['field']} | {item['code']} | {item['message']} |" for item in errors)
        return "\n".join(lines)
    rows = [[item["field"], item["code"], item["message"]] for item in errors]
    return "\n".join(lines) + "\n\n" + _format_table(["field", "code", "message"], rows)


def _detail_for(name: str, payload: dict[str, Any]) -> str:
    if name == "version":
        return str(payload.get("version", ""))
    if name == "account":
        return f"shop_id={payload.get('shop_id')} state={payload.get('shop_state')}"
    if name == "platform_configuration":
        return f"leaf_only={payload.get('catalog', {}).get('product_import_only_on_leaf')}"
    if name == "hierarchies":
        return f"count={payload.get('hierarchies_count')}"
    if name == "products_attributes":
        return f"count={payload.get('attributes_count')}"
    if name == "values_lists":
        return f"count={payload.get('values_lists_count')}"
    if name in {"products_imports", "offers", "offers_imports"}:
        return f"count={payload.get('total_count')}"
    if name == "locales":
        return ",".join(payload.get("codes", []))
    return ""


def _format_table(headers: list[str], rows: list[list[str]]) -> str:
    col_widths = [len(header) for header in headers]
    for row in rows:
        for i, cell in enumerate(row):
            col_widths[i] = max(col_widths[i], len(str(cell)))

    lines = []
    lines.append(" | ".join(header.ljust(col_widths[i]) for i, header in enumerate(headers)))
    lines.append("-+-".join("-" * width for width in col_widths))
    for row in rows:
        lines.append(" | ".join(str(cell).ljust(col_widths[i]) for i, cell in enumerate(row)))
    return "\n".join(lines)
