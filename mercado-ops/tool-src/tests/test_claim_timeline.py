from __future__ import annotations

import json
from pathlib import Path

from mercado_ops.core.claim_timeline import build_claim_timeline


def test_build_claim_timeline_writes_json_and_markdown(monkeypatch, tmp_path: Path) -> None:
    full_message = (
        "Buyer received a different color. "
        "The marketplace confirmed the buyer will return the product and receive a refund. "
        "This full message must appear in markdown without truncation."
    )

    def _fake_meli_get(path: str, workspace_dir: Path, store_key: str):  # noqa: ARG001
        if path == "/users/me":
            return {
                "id": 785287698,
                "seller_reputation": {
                    "metrics": {"claims": {"value": 1, "rate": 0.125}}
                },
            }
        if path == "/post-purchase/v1/claims/5529246762":
            return {
                "id": 5529246762,
                "resource_id": 2000016948871600,
                "status": "opened",
                "type": "mediations",
                "stage": "dispute",
                "resource": "order",
                "reason_id": "PDD9963",
                "date_created": "2026-06-16T23:19:30.000-04:00",
                "last_updated": "2026-06-16T23:21:06.000-04:00",
            }
        if path == "/post-purchase/v1/claims/5529246762/messages":
            return [
                {
                    "sender_role": "mediator",
                    "message": full_message,
                    "message_date": "2026-06-16T23:19:50.392-04:00",
                    "attachments": [{"filename": "evidence.jpg"}],
                }
            ]
        if path == "/orders/2000016948871600":
            return {
                "id": 2000016948871600,
                "date_created": "2026-06-15T11:38:34.000-04:00",
                "date_closed": "2026-06-15T11:38:38.000-04:00",
                "status": "paid",
                "shipping": {"id": 47304587403},
                "buyer": {"nickname": "BUYER1"},
                "payments": [
                    {
                        "id": 164224102180,
                        "status": "in_mediation",
                        "status_detail": "pending",
                        "date_created": "2026-06-15T11:38:35.000-04:00",
                        "date_approved": "2026-06-15T11:38:37.000-04:00",
                        "date_last_modified": "2026-06-16T23:20:31.000-04:00",
                    }
                ],
                "order_items": [
                    {
                        "item": {
                            "id": "MLC1956503687",
                            "title": "Poncho Nacional Hombre Acrilico Imitacion Cashmere",
                            "seller_sku": "poncho-acrylic-ethnic-001",
                            "variation_attributes": [
                                {"name": "Color", "value_name": "Azul marino"},
                                {"name": "Talla", "value_name": "M"},
                            ],
                        }
                    }
                ],
            }
        if path == "/shipments/47304587403":
            return {
                "id": 47304587403,
                "status": "delivered",
                "date_created": "2026-06-15T11:38:38.821-04:00",
                "date_first_printed": "2026-06-15T11:40:25.363-04:00",
                "last_updated": "2026-06-16T12:22:08.298-04:00",
                "status_history": {
                    "date_handling": "2026-06-15T11:38:43.000-04:00",
                    "date_ready_to_ship": "2026-06-15T11:38:46.775-04:00",
                    "date_shipped": "2026-06-15T11:56:00.000-04:00",
                    "date_first_visit": "2026-06-16T10:52:59.997-04:00",
                    "date_delivered": "2026-06-16T10:52:59.997-04:00",
                },
                "substatus_history": [
                    {
                        "date": "2026-06-15T11:38:40.799-04:00",
                        "substatus": "shipment_paid",
                        "status": "pending",
                    }
                ],
            }
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr("mercado_ops.core.claim_timeline.meli_get", _fake_meli_get)

    report, json_path, md_path = build_claim_timeline(
        tmp_path / "workspace",
        "jingjing-mlc",
        5529246762,
    )

    assert report["summary"]["claim_id"] == 5529246762
    assert report["summary"]["shipment_status"] == "delivered"
    assert report["summary"]["variation_summary"] == "Color=Azul marino, Talla=M"
    assert report["summary"]["latest_mediator_message"] == full_message
    assert report["summary"]["claim_created_at_labels"]["source_timezone"] == "UTC-04:00"
    assert report["summary"]["claim_created_at_labels"]["chile_timezone"] == "America/Santiago"
    assert report["summary"]["claim_created_at_labels"]["chile_local"].endswith("-04:00")
    assert any(event["kind"] == "claim_created" for event in report["events"])
    assert any(event["kind"] == "shipment_delivered" for event in report["events"])
    assert any(event["timestamp_labels"]["source_timezone"] == "UTC-04:00" for event in report["events"])
    assert json_path.exists()
    assert md_path.exists()

    persisted = json.loads(json_path.read_text(encoding="utf-8"))
    assert persisted["summary"]["claim_id"] == 5529246762
    markdown = md_path.read_text(encoding="utf-8")
    assert "## 事件流" in markdown
    assert full_message in markdown
    assert "正文:" in markdown
    assert "智利时间" in markdown
    assert "原始时区 UTC-04:00" in markdown
