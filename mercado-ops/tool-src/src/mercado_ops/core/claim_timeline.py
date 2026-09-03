"""Build a structured timeline for a Mercado Libre claim / dispute."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mercado_ops.meli.api_client import meli_get


_CHILE = ZoneInfo("America/Santiago")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _chile_iso(value: str | None) -> str | None:
    dt = _parse_dt(value)
    if dt is None:
        return None
    return dt.astimezone(_CHILE).isoformat(timespec="seconds")


def _source_timezone_label(value: str | None) -> str | None:
    dt = _parse_dt(value)
    if dt is None or dt.utcoffset() is None:
        return None
    offset = dt.utcoffset()
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    abs_minutes = abs(total_minutes)
    hours = abs_minutes // 60
    minutes = abs_minutes % 60
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _timestamp_with_labels(value: str | None) -> dict[str, str] | None:
    if not value:
        return None
    chile = _chile_iso(value)
    source_tz = _source_timezone_label(value)
    result = {
        "raw": value,
    }
    if source_tz:
        result["source_timezone"] = source_tz
    if chile:
        result["chile_local"] = chile
        result["chile_timezone"] = "America/Santiago"
    return result


def _short(text: str, limit: int = 180) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _item_from_order(order: dict[str, Any]) -> dict[str, Any]:
    order_items = order.get("order_items", [])
    if not order_items:
        return {}
    return order_items[0].get("item", {})


def _variation_summary(order: dict[str, Any]) -> str:
    item = _item_from_order(order)
    attrs = item.get("variation_attributes", [])
    parts: list[str] = []
    for attr in attrs:
        name = attr.get("name")
        value = attr.get("value_name")
        if name and value:
            parts.append(f"{name}={value}")
    return ", ".join(parts)


def _event(timestamp: str | None, kind: str, summary: str, source: str, **extra: Any) -> dict[str, Any] | None:
    if not timestamp:
        return None
    labels = _timestamp_with_labels(timestamp) or {"raw": timestamp}
    payload: dict[str, Any] = {
        "timestamp": timestamp,
        "timestamp_labels": labels,
        "timestamp_chile_local": _chile_iso(timestamp),
        "kind": kind,
        "summary": summary,
        "source": source,
    }
    payload.update(extra)
    return payload


def _claim_dir(workspace_dir: Path, store_key: str, claim_id: int) -> Path:
    return workspace_dir / "state" / store_key / "claims" / str(claim_id)


def _render_timeline_markdown(report: dict[str, Any]) -> str:
    summary = report["summary"]
    created_labels = summary.get("claim_created_at_labels") or {}
    updated_labels = summary.get("claim_updated_at_labels") or {}
    lines = [
        f"# 投诉时间线 {summary['claim_id']}",
        "",
        f"- store_key: `{report['store_key']}`",
        f"- stage/status: `{summary['stage']}` / `{summary['status']}`",
        f"- type: `{summary['type']}`",
        f"- reason_id: `{summary['reason_id']}`",
        f"- order_id: `{summary['order_id']}`",
        f"- item: `{summary['item_title']}`",
    ]
    if summary.get("variation_summary"):
        lines.append(f"- variation: `{summary['variation_summary']}`")
    if summary.get("seller_sku"):
        lines.append(f"- seller_sku: `{summary['seller_sku']}`")
    if summary.get("buyer_nickname"):
        lines.append(f"- buyer: `{summary['buyer_nickname']}`")
    if summary.get("payment_status"):
        lines.append(f"- payment_status: `{summary['payment_status']}`")
    if summary.get("shipment_status"):
        lines.append(f"- shipment_status: `{summary['shipment_status']}`")
    if created_labels:
        lines.append(
            f"- claim_created_at: `原始时区 {created_labels.get('source_timezone', '')} {created_labels.get('raw', '')}` / "
            f"`智利时间 {created_labels.get('chile_local', '')}`"
        )
    if updated_labels:
        lines.append(
            f"- claim_updated_at: `原始时区 {updated_labels.get('source_timezone', '')} {updated_labels.get('raw', '')}` / "
            f"`智利时间 {updated_labels.get('chile_local', '')}`"
        )
    if summary.get("latest_mediator_message"):
        lines.extend([
            "",
            "## 平台最新说明",
            "",
            summary["latest_mediator_message"],
        ])

    lines.extend([
        "",
        "## 事件流",
        "",
    ])
    for item in report["events"]:
        labels = item.get("timestamp_labels", {})
        source_timezone = labels.get("source_timezone", "source")
        raw = labels.get("raw", item["timestamp"])
        chile = labels.get("chile_local", item.get("timestamp_chile_local", ""))
        lines.append(
            f"- `智利时间 {chile}`  `原始时区 {source_timezone} {raw}`  "
            f"`{item['kind']}`  {item['summary']}"
        )
        if item.get("kind") == "claim_message" and item.get("message_text"):
            lines.append(f"  正文: {item['message_text']}")

    return "\n".join(lines).rstrip() + "\n"


def build_claim_timeline(
    workspace_dir: Path,
    store_key: str,
    claim_id: int,
) -> tuple[dict[str, Any], Path, Path]:
    user_info = meli_get("/users/me", workspace_dir, store_key)
    seller_rep = user_info.get("seller_reputation", {})

    claim = meli_get(
        f"/post-purchase/v1/claims/{claim_id}",
        workspace_dir,
        store_key,
    )
    messages = meli_get(
        f"/post-purchase/v1/claims/{claim_id}/messages",
        workspace_dir,
        store_key,
    )

    order: dict[str, Any] = {}
    shipment: dict[str, Any] = {}
    resource_id = claim.get("resource_id")
    if claim.get("resource") == "order" and resource_id:
        order = meli_get(
            f"/orders/{resource_id}",
            workspace_dir,
            store_key,
        )
        shipping_id = order.get("shipping", {}).get("id")
        if shipping_id:
            try:
                shipment = meli_get(
                    f"/shipments/{shipping_id}",
                    workspace_dir,
                    store_key,
                )
            except Exception:
                shipment = {}

    item = _item_from_order(order)
    variation_summary = _variation_summary(order)
    mediator_messages = [
        message for message in messages if message.get("sender_role") == "mediator"
    ] if isinstance(messages, list) else []
    latest_mediator_message = mediator_messages[-1]["message"] if mediator_messages else ""

    events: list[dict[str, Any]] = []

    def _append(event: dict[str, Any] | None) -> None:
        if event:
            events.append(event)

    _append(_event(
        order.get("date_created"),
        "order_created",
        f"订单创建: {order.get('id', resource_id)}",
        "orders",
    ))
    _append(_event(
        order.get("date_closed"),
        "order_closed",
        f"订单关闭/确认: {order.get('id', resource_id)}",
        "orders",
    ))

    for payment in order.get("payments", []):
        pid = payment.get("id")
        _append(_event(
            payment.get("date_created"),
            "payment_created",
            f"支付创建: payment={pid} status={payment.get('status', '')}",
            "orders.payments",
        ))
        _append(_event(
            payment.get("date_approved"),
            "payment_approved",
            f"支付批准: payment={pid} status={payment.get('status_detail', '')}",
            "orders.payments",
        ))
        _append(_event(
            payment.get("date_last_modified"),
            "payment_last_modified",
            f"支付状态更新: payment={pid} status={payment.get('status', '')}",
            "orders.payments",
        ))

    _append(_event(
        shipment.get("date_created"),
        "shipment_created",
        f"运单创建: shipment={shipment.get('id', '')} status={shipment.get('status', '')}",
        "shipments",
    ))
    _append(_event(
        shipment.get("date_first_printed"),
        "shipment_label_printed",
        f"首次打印面单: shipment={shipment.get('id', '')}",
        "shipments",
    ))

    status_history = shipment.get("status_history", {})
    history_map = {
        "date_handling": "shipment_handling",
        "date_ready_to_ship": "shipment_ready_to_ship",
        "date_shipped": "shipment_shipped",
        "date_first_visit": "shipment_first_visit",
        "date_delivered": "shipment_delivered",
        "date_cancelled": "shipment_cancelled",
        "date_returned": "shipment_returned",
        "date_not_delivered": "shipment_not_delivered",
    }
    for key, kind in history_map.items():
        timestamp = status_history.get(key)
        _append(_event(
            timestamp,
            kind,
            f"{kind}: shipment={shipment.get('id', '')}",
            "shipments.status_history",
            status=shipment.get("status", ""),
        ))

    for row in shipment.get("substatus_history", []):
        _append(_event(
            row.get("date"),
            "shipment_substatus",
            f"shipment substatus={row.get('substatus', '')} status={row.get('status', '')}",
            "shipments.substatus_history",
        ))

    _append(_event(
        shipment.get("last_updated"),
        "shipment_last_updated",
        f"运单最近更新: status={shipment.get('status', '')}",
        "shipments",
    ))

    _append(_event(
        claim.get("date_created"),
        "claim_created",
        f"投诉创建: claim={claim_id} stage={claim.get('stage', '')} reason_id={claim.get('reason_id', '')}",
        "claims",
    ))
    _append(_event(
        claim.get("last_updated"),
        "claim_last_updated",
        f"投诉最近更新: status={claim.get('status', '')}",
        "claims",
    ))

    for message in messages if isinstance(messages, list) else []:
        _append(_event(
            message.get("message_date") or message.get("date_created"),
            "claim_message",
            f"{message.get('sender_role', 'unknown')} 消息: {_short(message.get('message', ''))}",
            "claims.messages",
            sender_role=message.get("sender_role"),
            attachments_count=len(message.get("attachments", [])),
            message_text=message.get("message", ""),
        ))

    events = [item for item in events if item]
    events.sort(key=lambda row: row.get("timestamp", ""))

    summary = {
        "claim_id": claim_id,
        "seller_id": user_info.get("id"),
        "stage": claim.get("stage", ""),
        "status": claim.get("status", ""),
        "type": claim.get("type", ""),
        "reason_id": claim.get("reason_id", ""),
        "order_id": resource_id,
        "item_id": item.get("id", ""),
        "item_title": item.get("title", ""),
        "seller_sku": item.get("seller_sku", ""),
        "variation_summary": variation_summary,
        "buyer_nickname": order.get("buyer", {}).get("nickname", ""),
        "payment_status": (
            order.get("payments", [{}])[0].get("status", "")
            if order.get("payments") else ""
        ),
        "shipment_id": shipment.get("id"),
        "shipment_status": shipment.get("status", ""),
        "latest_mediator_message": latest_mediator_message,
        "claim_created_at": claim.get("date_created"),
        "claim_created_at_labels": _timestamp_with_labels(claim.get("date_created")),
        "claim_created_at_chile_local": _chile_iso(claim.get("date_created")),
        "claim_updated_at": claim.get("last_updated"),
        "claim_updated_at_labels": _timestamp_with_labels(claim.get("last_updated")),
        "claim_updated_at_chile_local": _chile_iso(claim.get("last_updated")),
    }

    report = {
        "store_key": store_key,
        "generated_at": datetime.now(_CHILE).isoformat(timespec="seconds"),
        "timezone": "America/Santiago",
        "summary": summary,
        "seller_reputation": seller_rep,
        "claim": claim,
        "order": order,
        "shipment": shipment,
        "messages": messages,
        "events": events,
    }

    claim_dir = _claim_dir(workspace_dir, store_key, claim_id)
    json_path = claim_dir / "timeline.latest.json"
    md_path = claim_dir / "timeline.latest.md"
    _write_json(json_path, report)
    _write_text(md_path, _render_timeline_markdown(report))
    return report, json_path, md_path
