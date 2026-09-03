"""Diagnose Mercado Libre order cancellations from order/claim evidence."""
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
    result = {"raw": value}
    if source_tz:
        result["source_timezone"] = source_tz
    if chile:
        result["chile_local"] = chile
        result["chile_timezone"] = "America/Santiago"
    return result


def _event(
    timestamp: str | None,
    kind: str,
    summary: str,
    source: str,
    **extra: Any,
) -> dict[str, Any] | None:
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


def _short(text: str, limit: int = 180) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _order_dir(workspace_dir: Path, store_key: str, order_id: int) -> Path:
    return workspace_dir / "state" / store_key / "orders" / str(order_id)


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


def _best_message_by_role(messages: list[dict[str, Any]], role: str) -> dict[str, Any] | None:
    candidates = [row for row in messages if row.get("sender_role") == role]
    if not candidates:
        return None
    if role == "complainant":
        candidates.sort(
            key=lambda row: (
                len((row.get("message") or "").strip()),
                row.get("message_date")
                or row.get("date_created")
                or row.get("last_updated")
                or "",
            )
        )
        return candidates[-1]
    candidates.sort(
        key=lambda row: (
            row.get("message_date")
            or row.get("date_created")
            or row.get("last_updated")
            or ""
        )
    )
    return candidates[-1]


def _claim_sort_key(claim: dict[str, Any]) -> tuple[str, str, str]:
    resolution = claim.get("resolution") or {}
    return (
        resolution.get("date_created", ""),
        claim.get("last_updated", ""),
        claim.get("date_created", ""),
    )


def _extract_claim_ids(order: dict[str, Any]) -> list[int]:
    claim_ids: list[int] = []
    for row in order.get("mediations", []) or []:
        raw = row.get("id")
        if raw is None:
            continue
        try:
            claim_ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    return claim_ids


def _root_cause_summary(
    order: dict[str, Any],
    claim: dict[str, Any],
    latest_buyer_message: str,
) -> str:
    cancel_detail = order.get("cancel_detail") or {}
    resolution = claim.get("resolution") or {}
    buyer_text = _short(latest_buyer_message) if latest_buyer_message else ""

    if cancel_detail.get("group") == "mediations":
        if claim.get("type") == "returns" and resolution.get("reason") == "item_returned":
            if buyer_text:
                return (
                    "订单并非秒级风控自动取消，而是买家发起退货争议后，"
                    f"Meli 介入并按 item_returned 结案。买家主要反馈: {buyer_text}"
                )
            return "订单并非秒级风控自动取消，而是买家发起退货争议后，Meli 介入并按 item_returned 结案。"
        return "订单由 Meli mediation 流程取消，需结合 claim 详情继续排查。"

    payments = order.get("payments", []) or []
    first_payment = payments[0] if payments else {}
    if first_payment.get("status_detail") == "bpp_refunded":
        return "支付被平台侧退款（bpp_refunded），但当前订单上未发现 seller-visible mediation/claim 证据。"

    return "未能仅凭订单表层字段锁定根因，需继续查看 cancel_detail、claim 和买家消息。"


def _return_status_summary(claim: dict[str, Any], shipment: dict[str, Any]) -> str:
    resolution = claim.get("resolution") or {}
    shipment_history = shipment.get("status_history", {}) or {}
    if resolution.get("reason") == "item_returned":
        if shipment_history.get("date_returned"):
            return (
                "平台已按 item_returned 结案，且正向运单状态历史包含 date_returned，"
                "业务上可视为已退回。"
            )
        return (
            "平台已按 item_returned 结案，业务上视为买家已退货；"
            "但当前 seller API 未暴露清晰的逆向物流轨迹。"
        )
    if claim.get("type") == "returns":
        return "存在退货 claim，但尚未看到 item_returned 结案结果。"
    if shipment_history.get("date_returned"):
        return "运单状态历史包含 date_returned，可视为物流侧已返回。"
    return "当前未看到明确的退货完成证据。"


def _render_markdown(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        f"# 订单取消排查 {summary['order_id']}",
        "",
        f"- store_key: `{report['store_key']}`",
        f"- order_status: `{summary['order_status']}`",
        f"- item: `{summary['item_title']}`",
    ]
    if summary.get("variation_summary"):
        lines.append(f"- variation: `{summary['variation_summary']}`")
    if summary.get("seller_sku"):
        lines.append(f"- seller_sku: `{summary['seller_sku']}`")
    if summary.get("buyer_nickname"):
        lines.append(f"- buyer: `{summary['buyer_nickname']}`")
    if summary.get("payment_status"):
        lines.append(
            f"- payment: `{summary['payment_status']}` / `{summary.get('payment_status_detail', '')}` / `{summary.get('payment_method_id', '')}`"
        )
    if summary.get("cancel_detail_group"):
        lines.append(
            f"- cancel_detail: `{summary['cancel_detail_group']}` / `{summary.get('cancel_detail_code', '')}` / requested_by=`{summary.get('cancel_requested_by', '')}`"
        )
    if summary.get("claim_id"):
        lines.append(
            f"- claim: `{summary['claim_id']}`  `{summary.get('claim_stage', '')}` / `{summary.get('claim_status', '')}` / `{summary.get('claim_type', '')}`"
        )
    if summary.get("resolution_reason"):
        lines.append(
            f"- resolution: `{summary['resolution_reason']}` / closed_by=`{summary.get('resolution_closed_by', '')}` / coverage=`{summary.get('resolution_applied_coverage', '')}`"
        )

    lines.extend([
        "",
        "## 根因结论",
        "",
        summary["root_cause_summary"],
        "",
        "## 退货状态",
        "",
        summary["return_status_summary"],
    ])

    if summary.get("latest_buyer_message"):
        lines.extend([
            "",
            "## 买家关键可见反馈",
            "",
            summary["latest_buyer_message"],
        ])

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


def build_order_cancellation_diagnosis(
    workspace_dir: Path,
    store_key: str,
    order_id: int,
) -> tuple[dict[str, Any], Path, Path]:
    user_info = meli_get("/users/me", workspace_dir, store_key)
    seller_rep = user_info.get("seller_reputation", {})
    order = meli_get(f"/orders/{order_id}", workspace_dir, store_key)

    shipment: dict[str, Any] = {}
    shipping_id = order.get("shipping", {}).get("id")
    if shipping_id:
        try:
            shipment = meli_get(f"/shipments/{shipping_id}", workspace_dir, store_key)
        except Exception:
            shipment = {}

    claim_threads: list[dict[str, Any]] = []
    for claim_id in _extract_claim_ids(order):
        claim = meli_get(f"/post-purchase/v1/claims/{claim_id}", workspace_dir, store_key)
        try:
            messages = meli_get(
                f"/post-purchase/v1/claims/{claim_id}/messages",
                workspace_dir,
                store_key,
            )
        except Exception:
            messages = []
        claim_threads.append({
            "claim_id": claim_id,
            "claim": claim,
            "messages": messages if isinstance(messages, list) else [],
        })

    primary_claim = {}
    primary_messages: list[dict[str, Any]] = []
    if claim_threads:
        claim_threads.sort(key=lambda row: _claim_sort_key(row["claim"]))
        primary_claim = claim_threads[-1]["claim"]
        primary_messages = claim_threads[-1]["messages"]

    latest_buyer_message = _best_message_by_role(primary_messages, "complainant") or {}
    latest_mediator_message = _best_message_by_role(primary_messages, "mediator") or {}
    item = _item_from_order(order)
    variation_summary = _variation_summary(order)
    cancel_detail = order.get("cancel_detail") or {}
    resolution = primary_claim.get("resolution") or {}
    payments = order.get("payments", []) or []
    first_payment = payments[0] if payments else {}

    events: list[dict[str, Any]] = []

    def _append(event: dict[str, Any] | None) -> None:
        if event:
            events.append(event)

    _append(_event(
        order.get("date_created"),
        "order_created",
        f"订单创建: {order_id}",
        "orders",
    ))
    _append(_event(
        order.get("date_closed"),
        "order_closed",
        f"订单关闭/确认: status={order.get('status', '')}",
        "orders",
    ))
    _append(_event(
        cancel_detail.get("date"),
        "order_cancel_detail",
        (
            f"订单取消原因写入: group={cancel_detail.get('group', '')} "
            f"code={cancel_detail.get('code', '')} requested_by={cancel_detail.get('requested_by', '')}"
        ),
        "orders.cancel_detail",
    ))

    for payment in payments:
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
            f"支付批准: payment={pid} status_detail={payment.get('status_detail', '')}",
            "orders.payments",
        ))
        _append(_event(
            payment.get("date_last_modified"),
            "payment_last_modified",
            f"支付更新: payment={pid} status={payment.get('status', '')}",
            "orders.payments",
        ))

    _append(_event(
        shipment.get("date_created"),
        "shipment_created",
        f"运单创建: shipment={shipment.get('id', '')} status={shipment.get('status', '')}",
        "shipments",
    ))
    _append(_event(
        shipment.get("last_updated"),
        "shipment_last_updated",
        f"运单最近更新: status={shipment.get('status', '')}",
        "shipments",
    ))
    for key, kind in {
        "date_delivered": "shipment_delivered",
        "date_returned": "shipment_returned",
        "date_not_delivered": "shipment_not_delivered",
        "date_cancelled": "shipment_cancelled",
    }.items():
        _append(_event(
            (shipment.get("status_history", {}) or {}).get(key),
            kind,
            f"{kind}: shipment={shipment.get('id', '')}",
            "shipments.status_history",
            status=shipment.get("status", ""),
        ))

    if primary_claim:
        claim_id = primary_claim.get("id") or claim_threads[-1]["claim_id"]
        _append(_event(
            primary_claim.get("date_created"),
            "claim_created",
            f"投诉创建: claim={claim_id} stage={primary_claim.get('stage', '')} type={primary_claim.get('type', '')}",
            "claims",
        ))
        _append(_event(
            primary_claim.get("last_updated"),
            "claim_last_updated",
            f"投诉最近更新: status={primary_claim.get('status', '')}",
            "claims",
        ))
        _append(_event(
            resolution.get("date_created"),
            "claim_resolution",
            (
                f"投诉结案: reason={resolution.get('reason', '')} "
                f"closed_by={resolution.get('closed_by', '')}"
            ),
            "claims.resolution",
        ))
    for message in primary_messages:
        _append(_event(
            message.get("message_date") or message.get("date_created"),
            "claim_message",
            f"{message.get('sender_role', 'unknown')} 消息: {_short(message.get('message', ''))}",
            "claims.messages",
            sender_role=message.get("sender_role"),
            message_text=message.get("message", ""),
            attachments_count=len(message.get("attachments", [])),
        ))

    events = [row for row in events if row]
    events.sort(key=lambda row: row.get("timestamp", ""))

    summary = {
        "order_id": order_id,
        "seller_id": user_info.get("id"),
        "order_status": order.get("status", ""),
        "order_status_detail": order.get("status_detail", ""),
        "order_created_at": order.get("date_created"),
        "order_closed_at": order.get("date_closed"),
        "cancel_detail_group": cancel_detail.get("group", ""),
        "cancel_detail_code": cancel_detail.get("code", ""),
        "cancel_detail_description": cancel_detail.get("description", ""),
        "cancel_requested_by": cancel_detail.get("requested_by", ""),
        "cancel_detail_at": cancel_detail.get("date"),
        "item_id": item.get("id", ""),
        "item_title": item.get("title", ""),
        "seller_sku": item.get("seller_sku", ""),
        "variation_summary": variation_summary,
        "buyer_nickname": order.get("buyer", {}).get("nickname", ""),
        "payment_id": first_payment.get("id"),
        "payment_status": first_payment.get("status", ""),
        "payment_status_detail": first_payment.get("status_detail", ""),
        "payment_method_id": first_payment.get("payment_method_id", ""),
        "transaction_amount": first_payment.get("transaction_amount"),
        "total_paid_amount": first_payment.get("total_paid_amount"),
        "claim_ids": [row["claim_id"] for row in claim_threads],
        "claim_id": primary_claim.get("id"),
        "claim_stage": primary_claim.get("stage", ""),
        "claim_status": primary_claim.get("status", ""),
        "claim_type": primary_claim.get("type", ""),
        "claim_reason_id": primary_claim.get("reason_id", ""),
        "resolution_reason": resolution.get("reason", ""),
        "resolution_closed_by": resolution.get("closed_by", ""),
        "resolution_applied_coverage": resolution.get("applied_coverage"),
        "resolution_date_created": resolution.get("date_created"),
        "latest_buyer_message": latest_buyer_message.get("message", ""),
        "latest_mediator_message": latest_mediator_message.get("message", ""),
        "shipment_id": shipment.get("id"),
        "shipment_status": shipment.get("status", ""),
        "root_cause_summary": _root_cause_summary(
            order,
            primary_claim,
            latest_buyer_message.get("message", ""),
        ),
        "return_status_summary": _return_status_summary(primary_claim, shipment),
    }

    report = {
        "store_key": store_key,
        "generated_at": datetime.now(_CHILE).isoformat(timespec="seconds"),
        "timezone": "America/Santiago",
        "summary": summary,
        "seller_reputation": seller_rep,
        "order": order,
        "shipment": shipment,
        "claims": claim_threads,
        "events": events,
    }

    order_dir = _order_dir(workspace_dir, store_key, order_id)
    json_path = order_dir / "cancel_diagnosis.latest.json"
    md_path = order_dir / "cancel_diagnosis.latest.md"
    _write_json(json_path, report)
    _write_text(md_path, _render_markdown(report))
    return report, json_path, md_path
