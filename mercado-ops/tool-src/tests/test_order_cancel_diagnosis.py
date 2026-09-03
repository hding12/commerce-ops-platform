from __future__ import annotations

import json
from argparse import Namespace
from pathlib import Path

from mercado_ops.cli.main import cmd_orders_cancel_diagnosis
from mercado_ops.core.order_cancel_diagnosis import build_order_cancellation_diagnosis


def test_build_order_cancellation_diagnosis_with_return_claim(
    monkeypatch,
    tmp_path: Path,
) -> None:
    buyer_message = "No era lo que esperaba, la foto se ve distinta y el hilo es muy delgado."
    mediator_message = "La compra fue cerrada con devolución del producto al comprador."

    def _fake_meli_get(path: str, workspace_dir: Path, store_key: str):  # noqa: ARG001
        if path == "/users/me":
            return {
                "id": 785287698,
                "seller_reputation": {
                    "metrics": {"claims": {"value": 2, "rate": 0.125}}
                },
            }
        if path == "/orders/2000016972549282":
            return {
                "id": 2000016972549282,
                "status": "cancelled",
                "status_detail": None,
                "date_created": "2026-06-16T16:22:56.000-04:00",
                "date_closed": "2026-06-16T16:22:57.000-04:00",
                "mediations": [{"id": 5530572545}],
                "cancel_detail": {
                    "group": "mediations",
                    "code": "mediations",
                    "description": "Mediations cancel the order",
                    "requested_by": "meli",
                    "date": "2026-06-19T16:36:46.000-04:00",
                },
                "buyer": {"nickname": "LISSETTEYESENIAGONZALEZARAY"},
                "shipping": {"id": 47316091386},
                "payments": [
                    {
                        "id": 163609628583,
                        "status": "refunded",
                        "status_detail": "bpp_refunded",
                        "payment_method_id": "account_money",
                        "transaction_amount": 25000.0,
                        "total_paid_amount": 25000.0,
                        "date_created": "2026-06-16T16:22:56.000-04:00",
                        "date_approved": "2026-06-16T16:22:56.000-04:00",
                        "date_last_modified": "2026-06-19T16:36:50.000-04:00",
                    }
                ],
                "order_items": [
                    {
                        "item": {
                            "id": "MLC123",
                            "title": "Poncho Nacional Hombre Acrilico Imitacion Cashmere",
                            "seller_sku": "poncho-acrylic-ethnic-001",
                            "variation_attributes": [
                                {"name": "Color", "value_name": "Morado"},
                            ],
                        }
                    }
                ],
            }
        if path == "/shipments/47316091386":
            return {
                "id": 47316091386,
                "status": "delivered",
                "date_created": "2026-06-16T16:22:58.000-04:00",
                "last_updated": "2026-06-19T16:36:49.000-04:00",
                "status_history": {
                    "date_delivered": "2026-06-17T10:00:00.000-04:00",
                },
            }
        if path == "/post-purchase/v1/claims/5530572545":
            return {
                "id": 5530572545,
                "resource": "order",
                "resource_id": 2000016972549282,
                "stage": "claim",
                "status": "closed",
                "type": "returns",
                "reason_id": "PDD9978",
                "date_created": "2026-06-19T15:22:00.000-04:00",
                "last_updated": "2026-06-19T16:36:46.000-04:00",
                "resolution": {
                    "reason": "item_returned",
                    "closed_by": "mediator",
                    "applied_coverage": True,
                    "date_created": "2026-06-19T16:35:41.000-04:00",
                },
                "related_entities": ["return"],
            }
        if path == "/post-purchase/v1/claims/5530572545/messages":
            return [
                {
                    "sender_role": "complainant",
                    "message": buyer_message,
                    "message_date": "2026-06-19T15:23:00.000-04:00",
                    "attachments": [],
                },
                {
                    "sender_role": "complainant",
                    "message": "No es lo que esperaba.",
                    "message_date": "2026-06-19T15:24:00.000-04:00",
                    "attachments": [],
                },
                {
                    "sender_role": "mediator",
                    "message": mediator_message,
                    "message_date": "2026-06-19T16:35:42.000-04:00",
                    "attachments": [],
                },
            ]
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(
        "mercado_ops.core.order_cancel_diagnosis.meli_get",
        _fake_meli_get,
    )

    report, json_path, md_path = build_order_cancellation_diagnosis(
        tmp_path / "workspace",
        "jingjing-mlc",
        2000016972549282,
    )

    summary = report["summary"]
    assert summary["cancel_detail_group"] == "mediations"
    assert summary["claim_id"] == 5530572545
    assert summary["resolution_reason"] == "item_returned"
    assert "退货争议" in summary["root_cause_summary"]
    assert buyer_message in summary["latest_buyer_message"]
    assert "已退货" in summary["return_status_summary"]
    assert any(event["kind"] == "claim_resolution" for event in report["events"])
    assert json_path.exists()
    assert md_path.exists()

    persisted = json.loads(json_path.read_text(encoding="utf-8"))
    assert persisted["summary"]["claim_id"] == 5530572545
    markdown = md_path.read_text(encoding="utf-8")
    assert "## 根因结论" in markdown
    assert buyer_message in markdown
    assert mediator_message in markdown


def test_build_order_cancellation_diagnosis_without_claims_falls_back_to_payment(
    monkeypatch,
    tmp_path: Path,
) -> None:
    def _fake_meli_get(path: str, workspace_dir: Path, store_key: str):  # noqa: ARG001
        if path == "/users/me":
            return {"id": 785287698, "seller_reputation": {}}
        if path == "/orders/123":
            return {
                "id": 123,
                "status": "cancelled",
                "date_created": "2026-06-16T11:00:00.000-04:00",
                "date_closed": "2026-06-16T11:00:03.000-04:00",
                "buyer": {"nickname": "BUYER1"},
                "payments": [
                    {
                        "id": 1,
                        "status": "refunded",
                        "status_detail": "bpp_refunded",
                        "payment_method_id": "debvisa",
                        "date_created": "2026-06-16T11:00:01.000-04:00",
                    }
                ],
                "order_items": [{"item": {"title": "Poncho"}}],
                "shipping": {},
            }
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(
        "mercado_ops.core.order_cancel_diagnosis.meli_get",
        _fake_meli_get,
    )

    report, _, _ = build_order_cancellation_diagnosis(
        tmp_path / "workspace",
        "jingjing-mlc",
        123,
    )

    summary = report["summary"]
    assert summary["claim_ids"] == []
    assert summary["claim_id"] is None
    assert "bpp_refunded" in summary["root_cause_summary"]


def test_cmd_orders_cancel_diagnosis_prints_summary(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    report = {
        "summary": {
            "order_id": 2000016972549282,
            "order_status": "cancelled",
            "cancel_detail_group": "mediations",
            "cancel_detail_code": "mediations",
            "cancel_requested_by": "meli",
            "claim_id": 5530572545,
            "claim_stage": "claim",
            "claim_status": "closed",
            "claim_type": "returns",
            "resolution_reason": "item_returned",
            "resolution_closed_by": "mediator",
            "root_cause_summary": "买家发起退货争议后由平台结案。",
            "return_status_summary": "平台已按 item_returned 结案。",
        }
    }

    def _fake_build(workspace_dir: Path, store_key: str, order_id: int):
        assert workspace_dir == tmp_path / "workspace"
        assert store_key == "jingjing-mlc"
        assert order_id == 2000016972549282
        return report, tmp_path / "a.json", tmp_path / "a.md"

    monkeypatch.setattr(
        "mercado_ops.cli.main.build_order_cancellation_diagnosis",
        _fake_build,
    )

    rc = cmd_orders_cancel_diagnosis(
        Namespace(
            store_key="jingjing-mlc",
            order_id=2000016972549282,
            workspace_dir=str(tmp_path / "workspace"),
        )
    )

    out = capsys.readouterr().out
    assert rc == 0
    assert "订单取消排查已生成" in out
    assert "claim: 5530572545" in out
    assert "resolution: item_returned" in out
