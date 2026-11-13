"""将已授权、固定版本的查询结果导出；不触发远端刷新。"""
import csv
import io
import json
from decimal import Decimal, InvalidOperation
from ..contracts.errors import InvalidArgumentError
from .read_service import _csv_cell
from .metric_calculations import click_cost

METRICS = ("impressions", "clicks", "conversions", "units", "revenue", "spend", "roas", "ctr", "cvr", "share", "topShare", "cpc")


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def export_analytics(report, *, kind, format, search="", sort="spend", ascending=False,
                     status_filter="all", performance_filter="all", roas_below=1, entity_keys=None):
    threshold = _number(roas_below)
    if (status_filter not in {"all", "active", "paused"}
            or performance_filter not in {"all", "spend_no_revenue", "roas_below"}
            or threshold is None or not 0 < threshold <= 1_000_000
            or (kind == "daily" and (status_filter != "all" or performance_filter != "all"))):
        raise InvalidArgumentError("广告对象筛选条件无效。")
    rows = list(report.get("daily" if kind == "daily" else "rows", []))
    rows = [{**row, "metrics": {**row["metrics"], "cpc": click_cost(row["metrics"])}}
            if row.get("metrics") is not None else row for row in rows]
    if entity_keys is not None:
        if (not isinstance(entity_keys, list) or not 2 <= len(entity_keys) <= 3
                or any(not isinstance(key, str) or not key or len(key) > 200 for key in entity_keys)
                or len(set(entity_keys)) != len(entity_keys) or kind != "table"
                or search or status_filter != "all" or performance_filter != "all"):
            raise InvalidArgumentError("请选择2至3个同层级对象进行比较。")
        by_key = {row.get("key"): row for row in rows}
        if any(key not in by_key for key in entity_keys):
            raise InvalidArgumentError("比较对象不在当前分析范围，请重新选择。")
        rows = [by_key[key] for key in entity_keys]
        if len({row.get("level") for row in rows}) != 1 or rows[0].get("level") not in {"campaign", "group", "item"}:
            raise InvalidArgumentError("只能比较同层级的广告对象。")
    if kind == "table":
        needle = search.strip().casefold()
        def matches(row):
            if needle and needle not in (str(row.get("name") or "") + " " + str(row.get("id") or "")).casefold():
                return False
            status = str(row.get("status") or "").lower()
            if status_filter == "active" and status not in {"active", "enabled"}:
                return False
            if status_filter == "paused" and status != "paused":
                return False
            metrics = row.get("metrics") or {}
            spend = _number(metrics.get("spend"))
            if performance_filter == "all":
                return True
            if spend is None or spend <= 0:
                return False
            if performance_filter == "spend_no_revenue":
                return _number(metrics.get("revenue")) == 0
            roas = _number(metrics.get("roas"))
            return roas is not None and 0 <= roas < threshold
        rows = [row for row in rows if matches(row)]
        rows.sort(key=lambda row: (str(row.get("name") or "").casefold(), str(row.get("id") or "")))
        def value(row):
            return _number((row.get("metrics") or {}).get(sort)) if sort in METRICS else str(row.get("name") or "")
        present = [r for r in rows if value(r) is not None]
        missing = [r for r in rows if value(r) is None]
        rows = sorted(present, key=value, reverse=not ascending) + missing
        if entity_keys is not None:
            rows.sort(key=lambda row: entity_keys.index(row["key"]))
    metadata = {k: report.get(k) for k in ("account_key", "version", "observed_at", "time_zone", "currency_id", "scope", "coverage")}
    metadata["derived_metrics"] = {"cpc": "spend / clicks"}
    if entity_keys is not None:
        metadata["comparison_keys"] = entity_keys
    if kind == "table":
        metadata["filters"] = {"search": search, "status_filter": status_filter,
                               "performance_filter": performance_filter, "roas_below": float(threshold)}
    if format == "json":
        return json.dumps({"metadata": metadata, "kind": kind, "rows": rows}, ensure_ascii=False, allow_nan=False)
    stream = io.StringIO(newline="")
    fields = ["account_key", "version", "observed_at", "time_zone", "currency_id", "date", "id", "name", "status", *METRICS]
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    for row in rows:
        metrics = row.get("metrics")
        flat = {**metadata, **row, **(metrics if isinstance(metrics, dict) else {})}
        writer.writerow({k: _csv_cell(flat.get(k)) for k in fields})
    return "\ufeff" + stream.getvalue()
