"""Format Mercado Libre claims / dispute reports."""
from __future__ import annotations


def _shorten(text: str, limit: int = 180) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def format_claims_report(store_key: str, claims: list[dict]) -> str:
    if not claims:
        return f"投诉列表  {store_key}\n\n当前没有 seller 侧可见的投诉/纠纷。"

    lines = [f"投诉列表  {store_key}", ""]
    for row in claims:
        lines.append(
            f"{row['claim_id']}  {row.get('stage', '')}/{row.get('status', '')}  "
            f"type={row.get('type', '')}  reason_id={row.get('reason_id', '')}"
        )
        lines.append(
            f"  order: {row.get('resource_id', '')}  buyer: {row.get('buyer_nickname', '')}  "
            f"item: {row.get('item_title', '')}"
        )
        if row.get("variation_summary"):
            lines.append(f"  variation: {row['variation_summary']}")
        if row.get("seller_sku"):
            lines.append(f"  seller_sku: {row['seller_sku']}  item_id: {row.get('item_id', '')}")
        lines.append(
            f"  created: {row.get('date_created', '')}  updated: {row.get('last_updated', '')}  "
            f"payment_status: {row.get('payment_status', '')}"
        )
        if row.get("last_message_text"):
            lines.append(
                f"  latest_message({row.get('last_message_sender_role', '')}): "
                f"{_shorten(row['last_message_text'])}"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
