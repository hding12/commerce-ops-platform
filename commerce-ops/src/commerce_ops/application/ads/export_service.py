"""将已授权、固定版本的查询结果导出；不触发远端刷新。"""
import csv
import io
import json
from .read_service import _csv_cell

METRICS = ("impressions", "clicks", "conversions", "units", "revenue", "spend", "roas", "ctr", "cvr", "share", "topShare")


def export_analytics(report, *, kind, format, search="", sort="spend", ascending=False):
    rows = list(report.get("daily" if kind == "daily" else "rows", []))
    if kind == "table":
        needle = search.strip().casefold()
        rows = [r for r in rows if not needle or needle in (str(r.get("name", "")) + " " + str(r.get("id", ""))).casefold()]
        def value(row):
            return row.get("metrics", {}).get(sort) if sort in METRICS else row.get("name")
        present = [r for r in rows if value(r) is not None]
        missing = [r for r in rows if value(r) is None]
        rows = sorted(present, key=value, reverse=not ascending) + missing
    metadata = {k: report.get(k) for k in ("account_key", "version", "observed_at", "time_zone", "currency_id", "scope", "coverage")}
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
